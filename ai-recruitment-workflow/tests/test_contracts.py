"""Phase 4 of the SaaS build plan: contract recruiting, timesheets, invoices, margin and the cash reserve."""

import io
from datetime import date, timedelta

from sqlalchemy import select

from recruitops.db import session_scope
from recruitops.models import Application, Task, Tenant
from recruitops.resumes import text_pdf
from tests.conftest import LEAD, OWNER, RECRUITER, apply, drain, portal_token

MONDAY = date.today() - timedelta(days=date.today().weekday())


def _setup(api, agency, with_supplier=True, insurance_days=365):
    T, E = agency["tenant"], agency["employer"]
    A = apply(api, agency)
    with session_scope() as s:
        cand = s.get(Application, A).candidate_id
    sup = None
    if with_supplier:
        sup = api("POST", f"/tenants/{T}/suppliers", LEAD,
                  data={"company": "Rivera Cloud LLC", "contact_name": "Jordan Rivera", "contact_email": "billing@rivera.test",
                        "insurance_expires_on": (date.today() + timedelta(days=insurance_days)).isoformat()},
                  files={"w9": ("w9.pdf", io.BytesIO(text_pdf("W-9 test")), "application/pdf"),
                         "insurance": ("coi.pdf", io.BytesIO(text_pdf("COI test")), "application/pdf")})["id"]
    eng = api("POST", f"/tenants/{T}/engagements", LEAD,
              json={"employer_id": E, "candidate_id": cand, "supplier_id": sup, "bill_rate": "120", "pay_rate": "90",
                    "start_date": MONDAY.isoformat(), "approver_contact_id": agency["contact"]})
    return T, cand, sup, eng


def test_contract_flow_to_the_cent(api, agency):
    T, cand, sup, eng = _setup(api, agency)
    assert eng["spread_per_hour"] == "30.00" and eng["status"] == "draft"
    api("POST", f"/tenants/{T}/engagements/{eng['id']}/start", LEAD, json={}, expect=403)  # owners start contracts
    api("POST", f"/tenants/{T}/cash-balances", OWNER, json={"as_of": date.today().isoformat(), "operating": "15000", "reserve": "0"})
    assert api("POST", f"/tenants/{T}/engagements/{eng['id']}/start", OWNER, json={})["status"] == "active"
    api("POST", f"/tenants/{T}/engagements/{eng['id']}/timesheets", RECRUITER,
        json={"week_start": (MONDAY + timedelta(days=1)).isoformat(), "hours": "40"}, expect=422)  # Mondays only
    api("POST", f"/tenants/{T}/engagements/{eng['id']}/timesheets", RECRUITER,
        json={"week_start": MONDAY.isoformat(), "hours": "37.3"}, expect=422)  # quarter hours
    ts = api("POST", f"/tenants/{T}/engagements/{eng['id']}/timesheets", RECRUITER,
             json={"week_start": MONDAY.isoformat(), "hours": "37.25"})
    tok = portal_token(T, "employer_contact", agency["contact"])
    assert api("GET", "/portal/api/employer/timesheets", token=tok)[0]["hours"] == "37.25"
    api("POST", f"/portal/api/employer/timesheets/{ts['id']}/decision", token=tok, json={"approve": True})
    api("POST", f"/portal/api/employer/timesheets/{ts['id']}/decision", token=tok, json={"approve": True}, expect=409)
    drain()
    inv = api("GET", f"/tenants/{T}/client-invoices", OWNER)
    bills = api("GET", f"/tenants/{T}/supplier-bills", OWNER)
    assert [i["amount"] for i in inv] == ["4470.00"] and [b["amount"] for b in bills] == ["3352.50"]  # 37.25 h
    m = api("GET", f"/tenants/{T}/contracts/margin", OWNER, params={"month": MONDAY.strftime("%Y-%m")})
    assert (m["billed"], m["supplier_pay"], m["spread"]) == ("4470.00", "3352.50", "1117.50")
    assert m["engagements"][0]["margin_percent"] == "25.0"
    api("POST", f"/tenants/{T}/client-invoices/{inv[0]['id']}/paid", LEAD, json={"paid_on": date.today().isoformat()})
    assert api("GET", f"/tenants/{T}/client-invoices", OWNER)[0]["status"] == "paid"


def test_plan_example_reserve_blocks_a_start_until_the_owner_decides(api, agency):
    T, cand, sup, eng = _setup(api, agency)
    r = api("GET", f"/tenants/{T}/contracts/reserve", OWNER)
    assert r["cash_entered"] is False and r["next_month_obligations"] == "0.00"
    api("POST", f"/tenants/{T}/cash-balances", OWNER, json={"as_of": date.today().isoformat(), "operating": "14399.99"})
    blocked = api("POST", f"/tenants/{T}/engagements/{eng['id']}/start", OWNER, json={}, expect=409)
    detail = blocked["detail"]["reserve"]
    assert detail["next_month_obligations"] == "14400.00" and detail["shortfall"] == "0.01"  # $90 x 160 h
    api("POST", f"/tenants/{T}/engagements/{eng['id']}/start", OWNER, json={"shortfall_decision": "short"}, expect=422)
    out = api("POST", f"/tenants/{T}/engagements/{eng['id']}/start", OWNER,
              json={"shortfall_decision": "Client prepaid the first month; accepted for 3 days."})
    assert out["status"] == "active" and out["reserve_decision"]["shortfall"] == "0.01"
    drain()  # the cash entry queued a reserve check: the dashboard shows the shortfall
    with session_scope() as s:
        assert s.scalar(select(Task).where(Task.tenant_id == T, Task.kind == "reserve_shortfall"))
    # Unpaid invoices are not cash; a distribution is checked against the same rule.
    api("POST", f"/tenants/{T}/cash-balances", OWNER, json={"as_of": date.today().isoformat(), "operating": "20000"})
    ok = api("POST", f"/tenants/{T}/contracts/distribution-check", OWNER, json={"amount": "5000"})
    assert ok["allowed"] and ok["reserve"]["covered"]
    api("POST", f"/tenants/{T}/contracts/distribution-check", OWNER, json={"amount": "6000"}, expect=409)


def test_client_paid_wages_are_left_out_and_supplier_documents_are_required(api, agency):
    T, cand, sup, eng = _setup(api, agency, insurance_days=-1)
    api("POST", f"/tenants/{T}/cash-balances", OWNER, json={"as_of": date.today().isoformat(), "operating": "50000"})
    r = api("POST", f"/tenants/{T}/engagements/{eng['id']}/start", OWNER, json={}, expect=409)
    assert "insurance valid from the start date" in r["detail"]
    E, contact = agency["employer"], agency["contact"]
    direct = api("POST", f"/tenants/{T}/engagements", LEAD,
                 json={"employer_id": E, "candidate_id": cand, "bill_rate": "40", "pay_rate": "30", "client_pays_wages": True,
                       "start_date": MONDAY.isoformat(), "approver_contact_id": contact})
    api("POST", f"/tenants/{T}/engagements/{direct['id']}/start", OWNER, json={})
    assert api("GET", f"/tenants/{T}/contracts/reserve", OWNER)["next_month_obligations"] == "0.00"
    api("POST", f"/tenants/{T}/engagements", LEAD,
        json={"employer_id": E, "candidate_id": cand, "bill_rate": "90", "pay_rate": "95", "start_date": MONDAY.isoformat(),
              "approver_contact_id": contact}, expect=422)  # pay above bill


def test_contracts_need_growth_and_amounts_are_cents(api, agency):
    from recruitops.contracts import cents, line_amount

    assert cents(__import__("decimal").Decimal("120.005")) == 12001 and line_amount(3725, 12000) == 447000
    with session_scope() as s:
        s.get(Tenant, agency["tenant"]).plan = "starter"
    api("GET", f"/tenants/{agency['tenant']}/contracts/reserve", OWNER, expect=402)
