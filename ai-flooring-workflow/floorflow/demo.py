"""``floorflow-demo``: the overview's workflow end to end on this machine, with stand-in AI, mail and billing.

A homeowner signs in, uploads a room photo, confirms dimensions, tries a floor in the photo and gets an early budget,
then shares the project with a contractor. The contractor corrects the room model, verifies it on site, prices it
with its own rate card, a manager signs off and approves sending; the homeowner accepts and the contractor schedules,
reserves materials and tracks costs. Output files go to ./data/demo/. Products, prices and rates are the overview's
illustrative examples: they show the mechanics, not real quotes or results.
"""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

OUT = Path("data/demo")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    db = OUT / "demo.db"
    db.unlink(missing_ok=True)
    for f in (OUT / "fake").glob("*"):
        f.unlink()
    os.environ.update({"FLOORFLOW_DATABASE_URL": f"sqlite:///{db}", "FLOORFLOW_DOCUMENT_STORE_PATH": str(OUT / "documents"),
                       "FLOORFLOW_FAKE_STATE_DIR": str(OUT / "fake"), "FLOORFLOW_PLATFORM_ADMINS": "ops@example.com",
                       "FLOORFLOW_AUTH_MODE": "dev", "FLOORFLOW_ENVIRONMENT": "development", "FLOORFLOW_JOB_BACKOFF_BASE_SECONDS": "0"})
    import logging

    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from floorflow.api import app
    from floorflow.config import get_settings
    from floorflow.db import session_scope
    from floorflow.models import Job, JobStatus, utcnow
    from floorflow.services import samples
    from floorflow.worker import run_until_idle

    get_settings.cache_clear()
    owner, estimator, manager = "owner@example-floors.test", "estimator@example-floors.test", "manager@example-floors.test"
    homeowner_email = "pat.homeowner@example.com"

    with TestClient(app) as c:
        logging.getLogger().setLevel(logging.WARNING)

        def call(method, path, who=estimator, token=None, **kw):
            headers = {"X-Portal-Token": token} if token else {"X-User-Email": who}
            r = c.request(method, path, headers=headers, **kw)
            if r.status_code >= 400:
                raise SystemExit(f"{method} {path}: {r.status_code} {r.text}")
            return r.json() if r.headers.get("content-type", "").startswith("application/json") else r

        def drain():
            for _ in range(40):
                with session_scope() as s:
                    for j in s.scalars(select(Job).where(Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                        j.next_run_at = utcnow()
                if run_until_idle() == 0:
                    break
            with session_scope() as s:
                dead = list(s.scalars(select(Job).where(Job.status == JobStatus.dead)))
                if dead:
                    raise SystemExit(f"jobs failed: {[(j.type, j.last_error) for j in dead]}")

        # ---- platform and company setup
        from floorflow.admin import main as admin

        admin(["seed-showcase"])
        T = call("POST", "/tenants", "ops@example.com", json={
            "name": "Example Floors", "slug": "example-floors", "owner_email": owner,
            "modules": ["measure", "estimate", "crm", "marketplace"], "service_area": {"zips": ["78701", "78702"]},
            "flooring_types": ["lvp", "laminate", "engineered_hardwood", "porcelain_tile"]})["id"]
        call("POST", f"/tenants/{T}/verify", "ops@example.com", params={"note": "licence and insurance checked (demo)"})
        call("PUT", f"/tenants/{T}/members", owner, json={"email": manager, "role": "manager"})
        call("PUT", f"/tenants/{T}/members", owner, json={"email": estimator, "role": "estimator"})
        call("POST", f"/tenants/{T}/catalog/import", manager,
             files={"file": ("catalog.csv", io.BytesIO(samples_catalog()), "text/csv")})
        drain()
        products = {p["sku"]: p["id"] for p in call("GET", f"/tenants/{T}/catalog")}
        card = call("POST", f"/tenants/{T}/rate-cards", manager, json={"name": "Standard", "rates": {"transition_each": "25.00"}})["id"]
        print(f"company: Example Floors, {len(products)} products, rate card v1 (the overview's example rates plus a $25 transition strip)")

        # ---- homeowner journey
        link = call("POST", "/homeowner/signin", json={"email": homeowner_email, "name": "Pat"})["dev_link"]
        tok = link.split("#t=", 1)[1]
        P = call("POST", "/homeowner/projects", token=tok, json={"title": "Living room and hall", "zip": "78701",
                                                                 "preferences": {"categories": ["lvp", "engineered_hardwood"]}})["id"]
        cap = call("POST", f"/homeowner/projects/{P}/captures", token=tok,
                   files={"file": ("living.jpg", io.BytesIO(samples.room_photo_jpeg()), "image/jpeg")}, data={"room_name": "Living room"})["id"]
        drain()
        m1 = call("POST", f"/homeowner/projects/{P}/models", token=tok, json={"rooms": samples.ROOMS})
        showcase = {p["sku"]: p["id"] for p in call("GET", "/homeowner/catalog", token=tok)}
        designs = {}
        for name, sku, pattern in (("Coastal oak LVP", "LVP-CO-7", "straight"), ("Oak herringbone", "EH-EO-75", "herringbone")):
            sel = [{"room_id": r["id"], "product_id": showcase[sku], "pattern": pattern} for r in samples.ROOMS]
            designs[name] = call("POST", f"/homeowner/projects/{P}/designs", token=tok, json={"name": name, "selections": sel})["id"]
        drain()
        for name, did in designs.items():
            img = call("GET", f"/homeowner/designs/{did}/previews/{cap}", token=tok).content
            (OUT / f"preview-{name.lower().replace(' ', '-')}.jpg").write_bytes(img)
        call("POST", f"/homeowner/projects/{P}/budget", token=tok, json={"room_model_id": m1["id"], "design_option_id": designs["Coastal oak LVP"]})
        drain()
        b = call("GET", f"/homeowner/projects/{P}/budgets", token=tok)[0]
        print(f"homeowner: {m1['area']:.0f} sq ft confirmed; early budget for LVP ${b['range']['low']}-${b['range']['high']} ({b['status']})")
        sugg = call("GET", f"/homeowner/projects/{P}/contractors", token=tok)["suggestions"]
        call("POST", f"/homeowner/projects/{P}/share", token=tok, json={"company_ids": [sugg[0]["company_id"]], "scopes": ["design", "photos", "contact"]})
        drain()
        print(f"homeowner shared the project with {sugg[0]['name']} (design, photos, contact; not the address)")

        # ---- contractor journey
        lead = call("GET", f"/tenants/{T}/leads")[0]
        call("PATCH", f"/tenants/{T}/leads/{lead['id']}", json={"status": "site_visit"})
        rooms = json.loads(json.dumps(samples.ROOMS))
        rooms[0]["polygon"] = [[0, 0], [20.2, 0], [20.2, 16], [0, 16]]  # the estimator's laser reading
        rooms[1]["polygon"] = [[20.2, 0], [30, 0], [30, 16], [20.2, 16]]
        m2 = call("POST", f"/tenants/{T}/projects/{P}/models", json={"rooms": rooms, "note": "site visit"})
        drain()
        call("POST", f"/tenants/{T}/models/{m2['id']}/review")
        net = {r["id"]: r["net_sqft"] for r in call("GET", f"/tenants/{T}/models/{m2['id']}")["metrics"]["rooms"]}
        ver = call("POST", f"/tenants/{T}/models/{m2['id']}/verify", json={
            "method": "laser", "rooms": {"living": round(net["living"] * 1.01, 1), "hall": round(net["hall"] * 0.995, 1)},
            "conditions": {"moisture_pct": 2.1, "subfloor": "plywood, sound", "leveling": "none needed", "existing_floor": "carpet"}})
        sel = [{"room_id": "living", "product_id": products["EH-EO-75"], "pattern": "straight"},
               {"room_id": "hall", "product_id": products["EH-EO-75"], "pattern": "straight"},
               {"room_id": "hall", "zone_id": "entry", "product_id": products["PT-CA-24"], "pattern": "straight"}]
        D = call("POST", f"/tenants/{T}/projects/{P}/designs", json={"name": "Engineered oak, tile entry", "selections": sel})["id"]
        call("POST", f"/tenants/{T}/projects/{P}/estimates", json={"room_model_id": m2["id"], "design_option_id": D, "rate_card_id": card})
        drain()
        est = [e for e in call("GET", f"/tenants/{T}/projects/{P}")["estimates"]][-1]
        call("POST", f"/tenants/{T}/estimates/{est['id']}/review")
        call("POST", f"/tenants/{T}/estimates/{est['id']}/signoff", manager)
        call("POST", f"/tenants/{T}/estimates/{est['id']}/proposals", json={"kind": "final", "schedule": "About 3 working days"})
        drain()
        prop = call("GET", f"/tenants/{T}/projects/{P}")["proposals"][-1]
        pending = call("POST", f"/tenants/{T}/proposals/{prop['id']}/send")
        call("POST", f"/tenants/{T}/approvals/{pending['approval_id']}", manager, json={"approve": True, "note": "checked"})
        drain()
        (OUT / f"{prop['number']}.pdf").write_bytes(call("GET", f"/tenants/{T}/proposals/{prop['id']}/pdf").content)
        (OUT / "takeoff.svg").write_bytes(call("GET", f"/tenants/{T}/models/{m2['id']}/takeoff.svg").content)
        (OUT / "room-model.gltf").write_bytes(call("GET", f"/tenants/{T}/models/{m2['id']}/model.gltf",
                                                  params={"design_option_id": D}).content)
        print(f"contractor: verified on site (deviation {ver['deviation']['deviation']:+.1%}), estimate ${est['total']} signed off, "
              f"proposal {prop['number']} approved and sent")

        # ---- acceptance and CRM
        mine = call("GET", f"/homeowner/projects/{P}/proposals", token=tok)[0]
        call("POST", f"/homeowner/proposals/{mine['id']}/decision", token=tok, json={"accept": True, "full_name": "Pat Homeowner", "agree": True})
        crew = call("POST", f"/tenants/{T}/crews", manager, json={"name": "Crew A", "sqft_per_day": 250})["id"]
        inst = call("POST", f"/tenants/{T}/projects/{P}/installations", manager, json={"crew_id": crew, "start_date": "2027-02-01"})
        orders = call("POST", f"/tenants/{T}/projects/{P}/orders", manager)
        call("POST", f"/tenants/{T}/projects/{P}/costs", manager, json={"category": "labor", "amount": "3100", "note": "crew A"})
        invs = call("GET", f"/tenants/{T}/projects/{P}/invoices", manager)
        cc = call("GET", f"/tenants/{T}/command-center")
        print(f"accepted: {len(invs)} milestone invoices, install {inst['start_date']} to {inst['end_date']}, {len(orders)} material orders")
        print(f"command center: {json.dumps(cc['kpis'], default=str)[:300]}")
        print(f"files: {', '.join(sorted(p.name for p in OUT.iterdir() if p.suffix in ('.jpg', '.pdf', '.svg', '.gltf')))} in {OUT}/")
    return 0


def samples_catalog() -> bytes:
    from floorflow.services.catalog import sample_csv

    return sample_csv()


if __name__ == "__main__":
    sys.exit(main())
