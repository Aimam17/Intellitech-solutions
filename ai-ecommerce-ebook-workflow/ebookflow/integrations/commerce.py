"""Shopify, Lulu print-on-demand, customer email and Teams alerts.

Shopify: apps created in the Dev Dashboard (the only option for new custom apps since 1 January 2026) exchange
their client id and secret for an Admin API token with the client credentials grant; tokens expire after about a
day, so the adapter refreshes them. Products are written with ``productSet`` as DRAFT and only made ACTIVE and
published after a person approves. Webhooks are verified with the app secret (``X-Shopify-Hmac-Sha256``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal

import httpx

log = logging.getLogger("ebookflow.commerce")


class CommerceError(Exception):
    pass


def verify_shopify_webhook(raw_body: bytes, hmac_header: str, secret: str) -> bool:
    if not secret or not hmac_header:
        return False
    digest = base64.b64encode(hmac.new(secret.encode(), raw_body, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(digest, hmac_header.strip())


# ---------------------------------------------------------------------------------------------- Shopify
@dataclass
class ShopifyProductInput:
    handle: str
    title: str
    description_html: str
    vendor: str
    product_type: str
    tags: list[str]
    variants: list[dict]  # [{sku, price, requires_shipping}]
    metafields: list[dict] = field(default_factory=list)


class Shop(ABC):
    @abstractmethod
    def upsert_draft(self, p: ShopifyProductInput) -> str: ...

    @abstractmethod
    def publish(self, product_gid: str) -> None: ...

    @abstractmethod
    def unpublish(self, product_gid: str) -> None: ...

    @abstractmethod
    def set_price(self, product_gid: str, sku: str, price: Decimal) -> None: ...

    @abstractmethod
    def create_discount(self, code: str, percent: int, starts_at: str, ends_at: str | None) -> str: ...

    @abstractmethod
    def fulfill_digital(self, order_gid: str) -> None: ...

    @abstractmethod
    def refund(self, order_gid: str, amount: Decimal, reason: str, idempotency_key: str) -> str: ...


class FakeShop(Shop):
    products: dict[str, dict] = {}
    calls: list[tuple] = []

    @classmethod
    def reset(cls):
        cls.products, cls.calls = {}, []

    def upsert_draft(self, p):
        gid = next((g for g, v in self.products.items() if v["handle"] == p.handle), None)
        gid = gid or f"gid://shopify/Product/{1000 + len(self.products)}"
        self.products[gid] = {**vars(p), "status": self.products.get(gid, {}).get("status", "DRAFT")}
        self.calls.append(("upsert_draft", gid))
        return gid

    def publish(self, gid):
        self.products[gid]["status"] = "ACTIVE"
        self.calls.append(("publish", gid))

    def unpublish(self, gid):
        self.products[gid]["status"] = "DRAFT"
        self.calls.append(("unpublish", gid))

    def set_price(self, gid, sku, price):
        for v in self.products[gid]["variants"]:
            if v["sku"] == sku:
                v["price"] = str(price)
        self.calls.append(("set_price", gid, sku, str(price)))

    def create_discount(self, code, percent, starts_at, ends_at):
        self.calls.append(("discount", code, percent))
        return f"gid://shopify/DiscountCodeNode/{len(self.calls)}"

    def fulfill_digital(self, order_gid):
        self.calls.append(("fulfill", order_gid))

    def refund(self, order_gid, amount, reason, idempotency_key):
        prior = next((c for c in self.calls if c[0] == "refund" and c[4] == idempotency_key), None)
        if prior:
            return prior[1]
        rid = f"gid://shopify/Refund/{len(self.calls) + 1}"
        self.calls.append(("refund", rid, order_gid, str(amount), idempotency_key))
        return rid


class ShopifyAdmin(Shop):
    def __init__(self, shop: str, client_id: str, client_secret: str, api_version: str,
                 client: httpx.Client | None = None):
        if not shop.endswith(".myshopify.com"):
            raise CommerceError("EBOOKFLOW_SHOPIFY_SHOP must be the store's myshopify.com domain")
        self.shop, self.client_id, self.client_secret, self.version = shop, client_id, client_secret, api_version
        self.http = client or httpx.Client(timeout=60)
        self._token: str | None = None
        self._expires = 0.0

    def _auth(self) -> str:
        if self._token and time.time() < self._expires - 300:
            return self._token
        r = self.http.post(f"https://{self.shop}/admin/oauth/access_token",
                           data={"grant_type": "client_credentials", "client_id": self.client_id,
                                 "client_secret": self.client_secret})
        r.raise_for_status()
        body = r.json()
        self._token, self._expires = body["access_token"], time.time() + float(body.get("expires_in", 86399))
        return self._token

    def gql(self, query: str, variables: dict | None = None) -> dict:
        for attempt in range(4):
            r = self.http.post(f"https://{self.shop}/admin/api/{self.version}/graphql.json",
                               headers={"X-Shopify-Access-Token": self._auth()},
                               json={"query": query, "variables": variables or {}})
            if r.status_code == 401 and attempt == 0:
                self._token = None
                continue
            if r.status_code == 429 or (r.status_code == 200 and "THROTTLED" in r.text):
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            body = r.json()
            if body.get("errors"):
                raise CommerceError(f"Shopify GraphQL errors: {json.dumps(body['errors'])[:500]}")
            return body["data"]
        raise CommerceError("Shopify throttled the request repeatedly")

    @staticmethod
    def _user_errors(payload: dict, name: str) -> None:
        errs = (payload.get(name) or {}).get("userErrors") or []
        if errs:
            raise CommerceError(f"{name}: {json.dumps(errs)[:500]}")

    def upsert_draft(self, p):
        data = self.gql(
            """mutation set($input: ProductSetInput!, $identifier: ProductSetIdentifiers) {
                 productSet(synchronous: true, input: $input, identifier: $identifier) {
                   product { id } userErrors { field message code } } }""",
            {"identifier": {"handle": p.handle},
             "input": {"title": p.title, "handle": p.handle, "descriptionHtml": p.description_html, "vendor": p.vendor,
                       "productType": p.product_type, "tags": p.tags, "status": "DRAFT",
                       "productOptions": [{"name": "Format", "values": [{"name": v["sku"]} for v in p.variants]}],
                       "variants": [{"sku": v["sku"], "price": str(v["price"]),
                                     "optionValues": [{"optionName": "Format", "name": v["sku"]}],
                                     "inventoryItem": {"requiresShipping": bool(v.get("requires_shipping")),
                                                       "tracked": False}} for v in p.variants],
                       "metafields": p.metafields}})
        self._user_errors(data, "productSet")
        return data["productSet"]["product"]["id"]

    def _online_store_publication(self) -> str:
        data = self.gql("{ publications(first: 20) { nodes { id name } } }")
        for node in data["publications"]["nodes"]:
            if node["name"] == "Online Store":
                return node["id"]
        raise CommerceError("Online Store publication not found")

    def publish(self, gid):
        data = self.gql("""mutation s($p: ProductUpdateInput!) { productUpdate(product: $p) { userErrors { message } } }""",
                        {"p": {"id": gid, "status": "ACTIVE"}})
        self._user_errors(data, "productUpdate")
        data = self.gql("""mutation pub($id: ID!, $input: [PublicationInput!]!) {
                             publishablePublish(id: $id, input: $input) { userErrors { field message } } }""",
                        {"id": gid, "input": [{"publicationId": self._online_store_publication()}]})
        self._user_errors(data, "publishablePublish")

    def unpublish(self, gid):
        data = self.gql("""mutation s($p: ProductUpdateInput!) { productUpdate(product: $p) { userErrors { message } } }""",
                        {"p": {"id": gid, "status": "DRAFT"}})
        self._user_errors(data, "productUpdate")

    def set_price(self, gid, sku, price):
        data = self.gql("""query v($id: ID!) { product(id: $id) { variants(first: 50) { nodes { id sku } } } }""",
                        {"id": gid})
        variant = next((v for v in data["product"]["variants"]["nodes"] if v["sku"] == sku), None)
        if variant is None:
            raise CommerceError(f"variant {sku} not found")
        data = self.gql("""mutation u($pid: ID!, $v: [ProductVariantsBulkInput!]!) {
                             productVariantsBulkUpdate(productId: $pid, variants: $v) { userErrors { message } } }""",
                        {"pid": gid, "v": [{"id": variant["id"], "price": str(price)}]})
        self._user_errors(data, "productVariantsBulkUpdate")

    def create_discount(self, code, percent, starts_at, ends_at):
        data = self.gql("""mutation d($d: DiscountCodeBasicInput!) { discountCodeBasicCreate(basicCodeDiscount: $d) {
                             codeDiscountNode { id } userErrors { field message } } }""",
                        {"d": {"title": code, "code": code, "startsAt": starts_at, "endsAt": ends_at,
                               "customerSelection": {"all": True},
                               "customerGets": {"value": {"percentage": percent / 100}, "items": {"all": True}}}})
        self._user_errors(data, "discountCodeBasicCreate")
        return data["discountCodeBasicCreate"]["codeDiscountNode"]["id"]

    def fulfill_digital(self, order_gid):
        data = self.gql("""query f($id: ID!) { order(id: $id) { fulfillmentOrders(first: 10) {
                             nodes { id status requestStatus lineItems(first: 50) { nodes { id remainingQuantity
                             lineItem { requiresShipping } } } } } } }""", {"id": order_gid})
        for fo in data["order"]["fulfillmentOrders"]["nodes"]:
            lines = [li for li in fo["lineItems"]["nodes"]
                     if not li["lineItem"]["requiresShipping"] and li["remainingQuantity"] > 0]
            if fo["status"] != "OPEN" or not lines:
                continue
            out = self.gql("""mutation c($f: FulfillmentInput!) { fulfillmentCreate(fulfillment: $f) {
                                fulfillment { id } userErrors { field message } } }""",
                           {"f": {"notifyCustomer": False, "lineItemsByFulfillmentOrder": [{
                               "fulfillmentOrderId": fo["id"],
                               "fulfillmentOrderLineItems": [{"id": li["id"], "quantity": li["remainingQuantity"]}
                                                             for li in lines]}]}})
            self._user_errors(out, "fulfillmentCreate")

    def refund(self, order_gid, amount, reason, idempotency_key):
        data = self.gql("""query t($id: ID!) { order(id: $id) { transactions(first: 10) { id kind status gateway
                             parentTransaction { id } } } }""", {"id": order_gid})
        sale = next((t for t in data["order"]["transactions"] if t["kind"] in ("SALE", "CAPTURE") and t["status"] == "SUCCESS"), None)
        if sale is None:
            raise CommerceError("no captured payment to refund")
        out = self.gql("""mutation r($input: RefundInput!) { refundCreate(input: $input) { refund { id }
                            userErrors { field message } } }""",
                       {"input": {"orderId": order_gid, "note": reason[:250], "notify": True,
                                  "transactions": [{"orderId": order_gid, "parentId": sale["id"], "kind": "REFUND",
                                                    "gateway": sale["gateway"], "amount": str(amount)}]}})
        self._user_errors(out, "refundCreate")
        return out["refundCreate"]["refund"]["id"]


# ---------------------------------------------------------------------------------------------- print on demand
@dataclass
class PrintRequest:
    external_id: str  # our order line id (idempotency)
    title: str
    quantity: int
    interior_url: str
    cover_url: str
    pod_package_id: str
    shipping_address: dict
    shipping_level: str = "MAIL"
    contact_email: str = ""


@dataclass
class PrintResult:
    job_id: str
    status: str
    cost: Decimal


class Printer(ABC):
    @abstractmethod
    def create_job(self, req: PrintRequest) -> PrintResult: ...

    @abstractmethod
    def status(self, job_id: str) -> dict: ...


class FakePrinter(Printer):
    jobs: dict[str, dict] = {}

    @classmethod
    def reset(cls):
        cls.jobs = {}

    def create_job(self, req):
        existing = next((j for j in self.jobs.values() if j["external_id"] == req.external_id), None)
        if existing:
            return PrintResult(existing["id"], existing["status"], Decimal(existing["cost"]))
        jid = f"LULU-{len(self.jobs) + 1:05d}"
        cost = Decimal("6.85") * req.quantity
        self.jobs[jid] = {"id": jid, "external_id": req.external_id, "status": "CREATED", "cost": str(cost),
                          "tracking": None}
        return PrintResult(jid, "CREATED", cost)

    def status(self, job_id):
        return self.jobs[job_id]


class LuluPrinter(Printer):
    def __init__(self, key: str, secret: str, base: str, client: httpx.Client | None = None):
        self.key, self.secret, self.base = key, secret, base.rstrip("/")
        self.http = client or httpx.Client(timeout=60)
        self._token, self._expires = None, 0.0

    def _auth(self) -> dict:
        if not self._token or time.time() > self._expires - 60:
            r = self.http.post(f"{self.base}/auth/realms/glasses/protocol/openid-connect/token",
                               data={"grant_type": "client_credentials"}, auth=(self.key, self.secret))
            r.raise_for_status()
            body = r.json()
            self._token, self._expires = body["access_token"], time.time() + float(body.get("expires_in", 3600))
        return {"Authorization": f"Bearer {self._token}"}

    def create_job(self, req):
        existing = self.http.get(f"{self.base}/print-jobs/", headers=self._auth(),
                                 params={"external_id": req.external_id}).json()
        for job in existing.get("results", []):
            if job.get("external_id") == req.external_id:
                return PrintResult(str(job["id"]), job["status"]["name"], Decimal(str(job.get("costs", {}).get("total_cost_incl_tax") or 0)))
        r = self.http.post(f"{self.base}/print-jobs/", headers=self._auth(), json={
            "external_id": req.external_id, "contact_email": req.contact_email, "shipping_level": req.shipping_level,
            "shipping_address": req.shipping_address,
            "line_items": [{"external_id": req.external_id, "title": req.title, "quantity": req.quantity,
                            "printable_normalization": {"pod_package_id": req.pod_package_id,
                                                        "cover": {"source_url": req.cover_url},
                                                        "interior": {"source_url": req.interior_url}}}]})
        if r.status_code >= 400:
            raise CommerceError(f"Lulu rejected the print job: {r.text[:500]}")
        job = r.json()
        cost = Decimal(str((job.get("costs") or {}).get("total_cost_incl_tax") or 0))
        return PrintResult(str(job["id"]), job["status"]["name"], cost)

    def status(self, job_id):
        r = self.http.get(f"{self.base}/print-jobs/{job_id}/", headers=self._auth())
        r.raise_for_status()
        return r.json()


# ---------------------------------------------------------------------------------------------- email and alerts
class Mailer(ABC):
    @abstractmethod
    def send(self, to: str, subject: str, body: str) -> str: ...


class FakeMailer(Mailer):
    sent: list[dict] = []

    @classmethod
    def reset(cls):
        cls.sent = []

    def send(self, to, subject, body):
        self.sent.append({"to": to, "subject": subject, "body": body})
        return f"fake-{len(self.sent)}"


class SesMailer(Mailer):
    def __init__(self, sender: str, region: str):
        import boto3

        self.ses, self.sender = boto3.client("sesv2", region_name=region), sender

    def send(self, to, subject, body):
        r = self.ses.send_email(FromEmailAddress=self.sender, Destination={"ToAddresses": [to]},
                                Content={"Simple": {"Subject": {"Data": subject}, "Body": {"Text": {"Data": body}}}})
        return r["MessageId"]


class Alerts:
    """Posts to a Microsoft Teams Workflows webhook (adaptive card). Without a URL, alerts go to the log only."""

    sent: list[dict] = []

    def __init__(self, url: str | None, client: httpx.Client | None = None):
        self.url = url
        self.http = client or (httpx.Client(timeout=10) if url else None)

    def notify(self, title: str, text: str, severity: str = "warning") -> None:
        log.warning("ALERT [%s] %s: %s", severity, title, text)
        Alerts.sent.append({"title": title, "text": text, "severity": severity})
        if not self.url:
            return
        card = {"type": "message", "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
                        "version": "1.4", "body": [
                            {"type": "TextBlock", "text": f"[{severity.upper()}] {title}", "weight": "Bolder",
                             "wrap": True},
                            {"type": "TextBlock", "text": text[:2000], "wrap": True}]}}]}
        try:
            self.http.post(self.url, json=card).raise_for_status()
        except httpx.HTTPError as e:  # alerting must never break the job that raised it
            log.error("Teams alert failed: %s", e)
