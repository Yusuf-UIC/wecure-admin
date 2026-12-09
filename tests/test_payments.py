"""Patient portal payments: deposit after choosing a hospital, consultation fees, invoices, billing history."""
import pytest
from fastapi.testclient import TestClient

from test_workflow import (
    act, activate_patient, case, login, new_case, owner_client, patient_act, patient_flash, portal, to_options,
)

from app.db import SessionLocal
from app.main import app
from app.models import AuditLog, Consultation, Invoice, Payment


@pytest.fixture(scope="module")
def started():
    with TestClient(app) as c:  # runs startup (migrations, seed) like the workflow tests
        yield c


def test_deposit_after_choice_and_billing_history(started):
    cid, resp = new_case("Payer One")
    ref = resp["case_ref"]
    p = activate_patient(cid)
    assert "Nothing to pay right now" in p.get("/billing").text
    to_options(cid)
    q = case(cid).quotations[0]

    # Choosing a hospital goes straight to the deposit checkout (20% of the 4,321 option).
    r = p.post(f"/cases/{ref}/choose", data={"quotation_id": q.id}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/pay/deposit-{cid}"
    page = p.get(f"/pay/deposit-{cid}").text
    assert "USD 864.20" in page and "Test checkout" in page
    case_page = p.get(f"/cases/{ref}").text
    assert "Payment due" in case_page and f"/pay/deposit-{cid}" in case_page

    # Another patient cannot see or pay it.
    other_cid, _ = new_case("Payer Other")
    other = activate_patient(other_cid)
    assert other.get(f"/pay/deposit-{cid}", follow_redirects=False).headers["location"] == "/billing"
    rr = other.post(f"/pay/deposit-{cid}", follow_redirects=True)
    assert any("not due" in t for _, t in patient_flash(rr)), (rr.status_code, rr.url, patient_flash(rr))

    r = p.post(f"/pay/deposit-{cid}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/billing/receipts/")
    receipt = p.get(r.headers["location"])
    assert receipt.status_code == 200 and "USD 864.20" in receipt.text
    assert other.get(r.headers["location"]).status_code == 404  # receipts are private

    c = case(cid)
    dep = [x for x in c.payments if x.kind == "deposit"]
    assert len(dep) == 1 and dep[0].verified and dep[0].method == "online" and dep[0].reference.startswith("DEMO-")
    # Paying twice is refused, and nothing is due any more.
    assert ("err" in {k for k, _ in patient_flash(p.post(f"/pay/deposit-{cid}", follow_redirects=True))})
    assert len([x for x in case(cid).payments if x.kind == "deposit"]) == 1
    billing = p.get("/billing").text
    assert "Nothing to pay right now" in billing and dep[0].reference in billing and "Paid online" in billing
    with SessionLocal() as db:
        assert db.query(AuditLog).filter_by(case_id=cid, action="payment_received_online").count() == 1

    # Finance can now confirm the booking with the online deposit.
    fin = login("finance@wcg.local")
    act(fin, cid, "confirm_hospital", {"confirmation_ref": "HOSP-OK"})
    act(fin, cid, "confirm_booking")
    assert case(cid).step == 8
    assert "online" in fin.get("/finance").text


def test_consultation_fee_and_invoice_paid_online(started):
    cid, resp = new_case("Payer Two")
    ref = resp["case_ref"]
    p = activate_patient(cid)
    patient_act(p, ref, "consultation", {"details": "Second opinion"})
    cons = case(cid).consultations[0]
    assert f"consultation-{cons.id}" not in p.get("/billing").text  # no fee set yet
    coord = owner_client(cid)
    act(coord, cid, "update_consultation", {"consultation_id": cons.id, "doctor_name": "Dr Test", "fee": "150"})
    assert f"/pay/consultation-{cons.id}" in p.get("/billing").text
    p.post(f"/pay/consultation-{cons.id}")
    with SessionLocal() as db:
        assert db.get(Consultation, cons.id).payment_status == "paid"
        assert db.query(Payment).filter_by(case_id=cid, kind="consultation").count() == 1

    with SessionLocal() as db:
        inv = Invoice(case_id=cid, ref="INV-TEST-1", amount=99.5, currency="USD", status="issued")
        db.add(inv)
        db.commit()
        inv_id = inv.id
    billing = p.get("/billing").text
    assert "INV-TEST-1" in billing and f"/pay/invoice-{inv_id}" in billing
    p.post(f"/pay/invoice-{inv_id}")
    with SessionLocal() as db:
        assert db.get(Invoice, inv_id).status == "paid"
        assert db.query(Payment).filter_by(case_id=cid, kind="balance").count() == 1
    assert "Nothing to pay right now" in p.get("/billing").text


def test_billing_needs_sign_in(started):
    r = portal().get("/billing", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert portal().post("/pay/deposit-1", follow_redirects=False).headers["location"] == "/login"
