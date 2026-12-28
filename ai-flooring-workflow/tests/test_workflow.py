"""The overview's journeys end to end: homeowner (capture, design, budget, share, accept) and contractor (correct,
verify, price, sign off, approve, send, schedule, order, invoice), plus the contractor's own customers."""

import io

from conftest import ESTIMATOR, INSTALLER, MANAGER, OWNER, contractor_project, dead_jobs, drain

from floorflow.config import get_settings
from floorflow.providers import mail_for
from floorflow.services import samples


def outbox():
    return mail_for("", get_settings()).sent


def _final_estimate(api, T, P, model_id, product, card, verify=True):
    api("POST", f"/tenants/{T}/models/{model_id}/review", ESTIMATOR)
    if verify:
        rooms = {r["id"]: r["net_sqft"] for r in api("GET", f"/tenants/{T}/models/{model_id}", ESTIMATOR)["metrics"]["rooms"]}
        api("POST", f"/tenants/{T}/models/{model_id}/verify", ESTIMATOR,
            json={"method": "laser", "rooms": {k: round(v * 1.01, 1) for k, v in rooms.items()},
                  "conditions": {"moisture_pct": 2.0, "subfloor": "plywood"}})
    D = api("POST", f"/tenants/{T}/projects/{P}/designs", ESTIMATOR,
            json={"name": "Oak", "selections": [{"room_id": r["id"], "product_id": product} for r in samples.ROOMS]})["id"]
    api("POST", f"/tenants/{T}/projects/{P}/estimates", ESTIMATOR, json={"room_model_id": model_id, "design_option_id": D, "rate_card_id": card})
    drain()
    est = api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR)["estimates"][-1]
    api("POST", f"/tenants/{T}/estimates/{est['id']}/review", ESTIMATOR)
    return est, D


def test_homeowner_to_contractor_to_acceptance(api, company, homeowner):
    T, tok, P = company["tenant"], homeowner["token"], homeowner["project"]
    # visualizer: the floor was found and a design renders into the photo
    cap = api("GET", f"/homeowner/projects/{P}", token=tok)["captures"][0]
    assert cap["status"] == "analyzed" and cap["analysis"]["floor_share"] > 0.2
    showcase = {p["sku"]: p["id"] for p in api("GET", "/homeowner/catalog", token=tok)}
    d = api("POST", f"/homeowner/projects/{P}/designs", token=tok,
            json={"name": "LVP", "selections": [{"room_id": r["id"], "product_id": showcase["LVP-CO-7"]} for r in samples.ROOMS]})["id"]
    drain()
    jpg = api("GET", f"/homeowner/designs/{d}/previews/{homeowner['capture']}", token=tok).content
    assert jpg[:2] == b"\xff\xd8"
    # early budget: a range, never a final price
    api("POST", f"/homeowner/projects/{P}/budget", token=tok, json={"room_model_id": homeowner["model"]["id"], "design_option_id": d})
    drain()
    b = api("GET", f"/homeowner/projects/{P}/budgets", token=tok)[0]
    assert b["status"] in ("conceptual", "preliminary") and float(b["range"]["low"]) < float(b["range"]["high"])
    # matching and consent
    sugg = api("GET", f"/homeowner/projects/{P}/contractors", token=tok)["suggestions"]
    assert [s["company_id"] for s in sugg] == [T]
    api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR, expect=404)  # nothing shared yet
    api("POST", f"/homeowner/projects/{P}/share", token=tok, json={"company_ids": [T], "scopes": ["design", "photos", "contact"]})
    drain()
    lead = api("GET", f"/tenants/{T}/leads", ESTIMATOR)[0]
    assert lead["status"] == "new" and lead["fee"] is None  # fees are off unless platform and company opt in
    seen = api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR)
    assert seen["customer_email"] == "pat@example.com" and seen.get("address") is None
    # contractor corrects, verifies, prices, signs off and sends
    m2 = api("POST", f"/tenants/{T}/projects/{P}/models", ESTIMATOR, json={"rooms": samples.ROOMS})
    drain()
    est, _ = _final_estimate(api, T, P, m2["id"], company["products"]["EH-EO-75"], company["card"])
    api("POST", f"/tenants/{T}/estimates/{est['id']}/signoff", ESTIMATOR, expect=403)  # managers sign off
    api("POST", f"/tenants/{T}/estimates/{est['id']}/signoff", MANAGER)
    api("POST", f"/tenants/{T}/estimates/{est['id']}/proposals", ESTIMATOR, json={"kind": "final"})
    drain()
    prop = api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR)["proposals"][-1]
    assert prop["status"] == "draft"
    sent = api("POST", f"/tenants/{T}/proposals/{prop['id']}/send", ESTIMATOR)
    assert sent["status"] == "pending_approval"
    drain()
    assert not [m for m in outbox() if "proposal" in m.subject.lower()]  # not sent before approval
    api("POST", f"/tenants/{T}/approvals/{sent['approval_id']}", ESTIMATOR, json={"approve": True}, expect=403)
    api("POST", f"/tenants/{T}/approvals/{sent['approval_id']}", MANAGER, json={"approve": True})
    drain()
    assert any(m.to == "pat@example.com" for m in outbox())
    # homeowner compares and accepts
    mine = api("GET", f"/homeowner/projects/{P}/proposals", token=tok)
    assert mine[0]["can_accept"] and mine[0]["verified_company"] is False
    pdf = api("GET", f"/homeowner/proposals/{mine[0]['id']}/pdf", token=tok).content
    assert pdf[:4] == b"%PDF"
    api("POST", f"/homeowner/proposals/{mine[0]['id']}/decision", token=tok, json={"accept": True, "full_name": "Pat H"}, expect=422)
    api("POST", f"/homeowner/proposals/{mine[0]['id']}/decision", token=tok, json={"accept": True, "full_name": "Pat H", "agree": True})
    # CRM: invoices, schedule, orders, costs, KPIs
    invs = api("GET", f"/tenants/{T}/projects/{P}/invoices", MANAGER)
    assert len(invs) == 3 and abs(sum(float(i["amount"]) for i in invs) - float(est["total"])) < 0.01
    crew = api("POST", f"/tenants/{T}/crews", MANAGER, json={"name": "A", "sqft_per_day": 300})["id"]
    inst = api("POST", f"/tenants/{T}/projects/{P}/installations", MANAGER, json={"crew_id": crew, "start_date": "2027-03-01"})
    assert inst["end_date"] == "2027-03-02"
    api("POST", f"/tenants/{T}/projects/{P}/installations", MANAGER, json={"crew_id": crew, "start_date": "2027-03-02"}, expect=409)
    orders = api("POST", f"/tenants/{T}/projects/{P}/orders", MANAGER)
    assert orders and all(o["units"] > 0 for o in orders)
    api("POST", f"/tenants/{T}/projects/{P}/costs", MANAGER, json={"category": "labor", "amount": "2000"})
    k = api("GET", f"/tenants/{T}/command-center", ESTIMATOR)["kpis"]
    assert float(k["booked_revenue"]) == float(est["total"]) and k["active_projects"] == 1 and k["proposal_conversion"] == 1.0
    assert dead_jobs() == []


def test_contractor_own_customer_link_and_preliminary_cannot_be_accepted(api, company):
    T = company["tenant"]
    P, m = contractor_project(api, company)
    est, _ = _final_estimate(api, T, P, m["id"], company["products"]["LVP-CO-7"], company["card"], verify=False)
    api("POST", f"/tenants/{T}/estimates/{est['id']}/signoff", MANAGER, expect=409)  # not verified on site
    api("POST", f"/tenants/{T}/estimates/{est['id']}/proposals", ESTIMATOR, json={"kind": "final"}, expect=409)
    api("POST", f"/tenants/{T}/estimates/{est['id']}/proposals", ESTIMATOR, json={"kind": "preliminary"})
    drain()
    prop = api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR)["proposals"][-1]
    api("POST", f"/tenants/{T}/proposals/{prop['id']}/send", MANAGER)
    drain()
    mail = [x for x in outbox() if x.to == "customer@example.com"][-1]
    token = mail.body.split("#t=", 1)[1].split()[0]
    view = api("GET", "/proposal-link", token=token)
    assert view["kind"] == "preliminary" and view["can_accept"] is False and view["status"] == "viewed"
    api("POST", "/proposal-link/decision", token=token, json={"accept": True, "full_name": "Sam Smith", "agree": True}, expect=409)
    assert api("GET", "/proposal-link/pdf", token=token).content[:4] == b"%PDF"


def test_measurement_beyond_tolerance_blocks_final(api, company):
    T = company["tenant"]
    P, m = contractor_project(api, company)
    api("POST", f"/tenants/{T}/models/{m['id']}/review", ESTIMATOR)
    r = api("POST", f"/tenants/{T}/models/{m['id']}/verify", ESTIMATOR,
            json={"method": "laser", "rooms": {"living": 360, "hall": 160}, "conditions": {"moisture_pct": 2}})
    assert r["within_tolerance"] is False and r["next"]
    est, _ = _final_estimate(api, T, P, m["id"], company["products"]["LVP-CO-7"], company["card"], verify=False)
    api("POST", f"/tenants/{T}/estimates/{est['id']}/signoff", MANAGER, expect=409)


def test_plan_upload_calibrate_and_trace(api, company):
    T = company["tenant"]
    P = api("POST", f"/tenants/{T}/projects", ESTIMATOR, json={"title": "Plan job"})["id"]
    cap = api("POST", f"/tenants/{T}/projects/{P}/captures", ESTIMATOR, data={"kind": "floor_plan"},
              files={"file": ("plan.png", io.BytesIO(samples.floor_plan_png()), "image/png")})
    drain()
    c = api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR)["captures"][0]
    assert c["status"] == "needs_input"  # waits for a scale
    _, bar = samples.floor_plan()
    api("POST", f"/tenants/{T}/captures/{cap['id']}/calibration", ESTIMATOR, json={"p1": [40, 0], "p2": [40 + bar, 0], "length_ft": 20})
    drain()
    proj = api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR)
    assert proj["models"] and proj["models"][0]["scale_status"] == "calibrated"
    assert 430 < proj["models"][0]["area"] < 480
    assert api("GET", f"/tenants/{T}/models/{proj['models'][0]['id']}/model.gltf", INSTALLER).json()["asset"]["version"] == "2.0"


def test_roomplan_scan_import(api, company):
    import json

    T = company["tenant"]
    P = api("POST", f"/tenants/{T}/projects", ESTIMATOR, json={"title": "Scan job"})["id"]
    doc = {"format": "floorflow-roomplan-v1", "floors": [{"name": "Den", "corners": [[0, 0], [4, 0], [4, 3], [0, 3]]}]}
    api("POST", f"/tenants/{T}/projects/{P}/captures", ESTIMATOR,
        files={"file": ("scan.json", io.BytesIO(json.dumps(doc).encode()), "application/json")})
    drain()
    proj = api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR)
    assert proj["models"][0]["scale_status"] == "scanned" and abs(proj["models"][0]["area"] - 129.17) < 0.5


def test_catalog_price_change_needs_manager_and_estimates_keep_their_revision(api, company):
    T = company["tenant"]
    from floorflow.services.catalog import sample_csv

    csv = sample_csv().decode().replace("LVP-CO-7,Sample Mills,Coastal Oak LVP,lvp,Natural oak,#b8936a,Matte,48,7,6.5,20,carton,,floating,3.50",
                                        "LVP-CO-7,Sample Mills,Coastal Oak LVP,lvp,Natural oak,#b8936a,Matte,48,7,6.5,20,carton,,floating,4.50")
    api("POST", f"/tenants/{T}/catalog/import", MANAGER, files={"file": ("c.csv", io.BytesIO(csv.encode()), "text/csv")})
    drain()
    lvp = next(p for p in api("GET", f"/tenants/{T}/catalog", ESTIMATOR) if p["sku"] == "LVP-CO-7")
    assert float(lvp["price"]["material_cost_sqft"]) == 3.50  # held: a 29% change waits for approval
    appr = [a for a in api("GET", f"/tenants/{T}/approvals", MANAGER) if a["action"] == "price.change"]
    assert appr
    api("POST", f"/tenants/{T}/approvals/{appr[0]['id']}", MANAGER, json={"approve": True})
    drain()
    lvp = next(p for p in api("GET", f"/tenants/{T}/catalog", ESTIMATOR) if p["sku"] == "LVP-CO-7")
    assert float(lvp["price"]["material_cost_sqft"]) == 4.50
    assert len(api("GET", f"/tenants/{T}/catalog/{lvp['id']}/revisions", ESTIMATOR)) == 2


def test_owner_signs_off_large_discount_and_unpriced_items_block_final(api, company):
    T = company["tenant"]
    P, m = contractor_project(api, company)
    api("POST", f"/tenants/{T}/models/{m['id']}/review", ESTIMATOR)
    rooms = {r["id"]: r["net_sqft"] for r in api("GET", f"/tenants/{T}/models/{m['id']}", ESTIMATOR)["metrics"]["rooms"]}
    api("POST", f"/tenants/{T}/models/{m['id']}/verify", ESTIMATOR, json={"method": "laser", "rooms": rooms, "conditions": {"moisture_pct": 2}})
    D = api("POST", f"/tenants/{T}/projects/{P}/designs", ESTIMATOR,
            json={"name": "x", "selections": [{"room_id": r["id"], "product_id": company["products"]["LVP-CO-7"]} for r in samples.ROOMS]})["id"]
    bare = api("POST", f"/tenants/{T}/rate-cards", MANAGER, json={"name": "Bare", "rates": {}})["id"]
    api("POST", f"/tenants/{T}/projects/{P}/estimates", ESTIMATOR,
        json={"room_model_id": m["id"], "design_option_id": D, "rate_card_id": bare, "options": {"discount_pct": 0.2}})
    drain()
    est = api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR)["estimates"][-1]
    api("POST", f"/tenants/{T}/estimates/{est['id']}/review", ESTIMATOR)
    r = api("POST", f"/tenants/{T}/estimates/{est['id']}/signoff", MANAGER, expect=409)
    assert "transition" in r["detail"].lower()  # the doorways have transitions with no unit price yet
    card2 = api("POST", f"/tenants/{T}/rate-cards", MANAGER, json={"name": "Bare", "rates": {"transition_each": "25"}})
    assert card2["version"] == 2
    api("POST", f"/tenants/{T}/projects/{P}/estimates", ESTIMATOR,
        json={"room_model_id": m["id"], "design_option_id": D, "rate_card_id": card2["id"], "options": {"discount_pct": 0.2}})
    drain()
    est = api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR)["estimates"][-1]
    api("POST", f"/tenants/{T}/estimates/{est['id']}/review", ESTIMATOR)
    api("POST", f"/tenants/{T}/estimates/{est['id']}/signoff", MANAGER, expect=403)
    assert api("POST", f"/tenants/{T}/estimates/{est['id']}/signoff", OWNER)["status"] == "final"
