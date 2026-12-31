"""Billing: Stripe for agency SaaS subscriptions and employer placement invoices; an in-memory fake for tests.

Placement invoices are created as drafts, itemized, finalized and sent with collection_method=send_invoice (the
employer pays by the agreement's terms). Every request carries an idempotency key so a retried job never bills
twice. Webhooks are verified with the endpoint's signing secret.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal

import httpx


class BillingError(Exception):
    pass


@dataclass
class InvoiceResult:
    invoice_id: str
    status: str
    hosted_url: str | None = None


class Billing(ABC):
    @abstractmethod
    def ensure_customer(self, name: str, email: str | None, metadata: dict, existing_id: str | None) -> str: ...

    @abstractmethod
    def placement_invoice(self, customer_id: str, amount: Decimal, description: str, days_until_due: int,
                          metadata: dict, idempotency_key: str) -> InvoiceResult: ...

    @abstractmethod
    def subscription_checkout(self, customer_id: str, price_id: str, success_url: str, cancel_url: str,
                              metadata: dict, trial_end: int | None = None) -> str:
        """A Stripe Checkout URL. ``trial_end`` (unix seconds): no charge until then."""

    @abstractmethod
    def cancel_subscription(self, subscription_id: str, at_period_end: bool = True) -> dict:
        """Stop renewing. Returns {"status", "current_period_end"}."""

    @abstractmethod
    def usage_item(self, customer_id: str, amount: Decimal, description: str, metadata: dict,
                   idempotency_key: str) -> str:
        """A pending invoice item: Stripe adds it to the customer's next subscription invoice."""

    @abstractmethod
    def change_subscription(self, subscription_id: str, price_id: str, prorate: bool, metadata: dict) -> dict:
        """Move a subscription to another price. Returns {"status", "current_period_end" (unix seconds)}."""


class FakeBilling(Billing):
    def __init__(self):
        self.customers: dict[str, dict] = {}
        self.invoices: dict[str, dict] = {}

    def ensure_customer(self, name, email, metadata, existing_id):
        if existing_id:
            return existing_id
        cid = f"cus_fake{len(self.customers) + 1}"
        self.customers[cid] = {"name": name, "email": email, "metadata": metadata}
        return cid

    def placement_invoice(self, customer_id, amount, description, days_until_due, metadata, idempotency_key):
        for inv_id, inv in self.invoices.items():
            if inv["key"] == idempotency_key:
                return InvoiceResult(inv_id, inv["status"])
        inv_id = f"in_fake{len(self.invoices) + 1}"
        self.invoices[inv_id] = {"key": idempotency_key, "customer": customer_id, "amount": str(amount),
                                 "description": description, "status": "open", "metadata": metadata}
        return InvoiceResult(inv_id, "open", f"https://invoice.example/{inv_id}")

    def subscription_checkout(self, customer_id, price_id, success_url, cancel_url, metadata, trial_end=None):
        self.checkouts = [*getattr(self, "checkouts", []), {"customer": customer_id, "price": price_id,
                                                             "metadata": metadata, "trial_end": trial_end}]
        return f"https://checkout.example/{customer_id}/{price_id}"

    def cancel_subscription(self, subscription_id, at_period_end=True):
        self.cancels = [*getattr(self, "cancels", []), {"subscription": subscription_id, "at_period_end": at_period_end}]
        return {"status": "active", "current_period_end": None}

    def change_subscription(self, subscription_id, price_id, prorate, metadata):
        self.changes = [*getattr(self, "changes", []), {"subscription": subscription_id, "price": price_id,
                                                         "prorate": prorate, "metadata": metadata}]
        return {"status": "active", "current_period_end": None}

    def usage_item(self, customer_id, amount, description, metadata, idempotency_key):
        self.items = getattr(self, "items", {})
        if idempotency_key not in self.items:
            self.items[idempotency_key] = {"customer": customer_id, "amount": str(amount), "description": description}
        return f"ii_fake_{len(self.items)}"


def _cents(amount: Decimal) -> int:
    return int((amount * 100).quantize(Decimal("1")))


class StripeBilling(Billing):
    base = "https://api.stripe.com/v1"

    def __init__(self, api_key: str, client: httpx.Client | None = None):
        self.http = client or httpx.Client(timeout=30, auth=(api_key, ""))

    def _post(self, path: str, data: dict, key: str | None = None) -> dict:
        headers = {"Idempotency-Key": key} if key else {}
        r = self.http.post(f"{self.base}/{path}", data=data, headers=headers)
        if r.status_code >= 300:
            raise BillingError(f"Stripe {path} failed ({r.status_code}): {r.json().get('error', {}).get('message', '')}")
        return r.json()

    def _get(self, path: str) -> dict:
        r = self.http.get(f"{self.base}/{path}")
        if r.status_code >= 300:
            raise BillingError(f"Stripe {path} failed ({r.status_code}): {r.json().get('error', {}).get('message', '')}")
        return r.json()

    def change_subscription(self, subscription_id, price_id, prorate, metadata):
        current = self._get(f"subscriptions/{subscription_id}")
        item = current["items"]["data"][0]["id"]
        out = self._post(f"subscriptions/{subscription_id}",
                         {"items[0][id]": item, "items[0][price]": price_id,
                          "proration_behavior": "create_prorations" if prorate else "none", **self._meta(metadata)},
                         key=f"change-{subscription_id}-{price_id}-{int(prorate)}")
        return {"status": out.get("status"), "current_period_end": out.get("current_period_end")}

    @staticmethod
    def _meta(metadata: dict) -> dict:
        return {f"metadata[{k}]": str(v) for k, v in metadata.items()}

    def ensure_customer(self, name, email, metadata, existing_id):
        if existing_id:
            return existing_id
        data = {"name": name, **self._meta(metadata)}
        if email:
            data["email"] = email
        return self._post("customers", data, key=f"customer-{metadata.get('employer_id') or metadata.get('tenant_id')}")["id"]

    def placement_invoice(self, customer_id, amount, description, days_until_due, metadata, idempotency_key):
        inv = self._post("invoices", {"customer": customer_id, "collection_method": "send_invoice",
                                      "days_until_due": days_until_due, "auto_advance": "false",
                                      "pending_invoice_items_behavior": "exclude", "description": description,
                                      **self._meta(metadata)}, key=f"{idempotency_key}-invoice")
        self._post("invoiceitems", {"customer": customer_id, "invoice": inv["id"], "amount": _cents(amount),
                                    "currency": "usd", "description": description}, key=f"{idempotency_key}-item")
        self._post(f"invoices/{inv['id']}/finalize", {}, key=f"{idempotency_key}-finalize")
        sent = self._post(f"invoices/{inv['id']}/send", {}, key=f"{idempotency_key}-send")
        return InvoiceResult(sent["id"], sent.get("status", "open"), sent.get("hosted_invoice_url"))

    def subscription_checkout(self, customer_id, price_id, success_url, cancel_url, metadata, trial_end=None):
        s = self._post("checkout/sessions", {"mode": "subscription", "customer": customer_id,
                                             "line_items[0][price]": price_id, "line_items[0][quantity]": 1,
                                             "success_url": success_url, "cancel_url": cancel_url,
                                             **self._meta(metadata),
                                             **({"subscription_data[trial_end]": trial_end} if trial_end else {}),
                                             **{f"subscription_data[metadata][{k}]": str(v) for k, v in metadata.items()}})
        return s["url"]

    def cancel_subscription(self, subscription_id, at_period_end=True):
        if at_period_end:
            out = self._post(f"subscriptions/{subscription_id}", {"cancel_at_period_end": "true"},
                             key=f"cancel-{subscription_id}")
        else:
            r = self.http.delete(f"{self.base}/subscriptions/{subscription_id}")
            if r.status_code >= 300:
                raise BillingError(f"Stripe cancel failed ({r.status_code})")
            out = r.json()
        return {"status": out.get("status"), "current_period_end": out.get("current_period_end")}

    def usage_item(self, customer_id, amount, description, metadata, idempotency_key):
        item = self._post("invoiceitems", {"customer": customer_id, "amount": _cents(amount), "currency": "usd",
                                           "description": description, **self._meta(metadata)}, key=idempotency_key)
        return item["id"]


def verify_webhook(payload: bytes, signature_header: str, secret: str, tolerance: int = 300,
                   now: float | None = None) -> bool:
    """Stripe-Signature: t=<ts>,v1=<hex hmac-sha256(secret, "<ts>.<payload>")>."""
    try:
        parts = dict(p.split("=", 1) for p in signature_header.split(",") if "=" in p)
        ts = int(parts["t"])
    except (KeyError, ValueError):
        return False
    if abs((now or time.time()) - ts) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    candidates = [v for k, v in (p.split("=", 1) for p in signature_header.split(",") if "=" in p) if k == "v1"]
    return any(hmac.compare_digest(expected, c) for c in candidates)
