"""End-to-end tests through the HTTP layer: the full 12-step flow, alternate paths and RBAC."""
import os
import re
import shutil
import tempfile
from datetime import timedelta

TMP = tempfile.mkdtemp(prefix="wcg-test-")
os.environ["WCG_DATA_DIR"] = TMP
os.environ["WCG_SEED_DEMO"] = "0"
os.environ["WCG_ESCALATION_INTERVAL"] = "0"
os.environ["WCG_SEED_PASSWORD"] = "test-password-1"

# Tests run against their own PostgreSQL database (wcg_test, created by docker-compose) and wipe it first.
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"), override=False)
TEST_DB = os.getenv("WCG_TEST_DATABASE_URL", "postgresql+psycopg://wcg:wcg_dev_password@127.0.0.1:5433/wcg_test")
os.environ["WCG_DATABASE_URL"] = TEST_DB
os.environ["WCG_MIGRATION_DATABASE_URL"] = TEST_DB  # never migrate the real database from tests
if TEST_DB.startswith("postgresql"):
    from sqlalchemy import create_engine, text  # noqa: E402

    _e = create_engine(TEST_DB)
    with _e.begin() as _c:
        _c.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    _e.dispose()

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, Case, Hospital, Patient, utcnow  # noqa: E402
from app.services import run_escalations  # noqa: E402

PW = "test-password-1"


@pytest.fixture(scope="module")
def started():
    with TestClient(app) as c:
        yield c
    shutil.rmtree(TMP, ignore_errors=True)


def login(email):
    c = TestClient(app)
    r = c.post("/login", data={"email": email, "password": PW}, follow_redirects=False)
    assert r.status_code == 303 and "/login" not in r.headers["location"], f"login failed for {email}"
    return c


def act(client, case_id, name, data=None, files=None, expect_ok=True):
    r = client.post(f"/cases/{case_id}/act/{name}", data=data or {}, files=files, follow_redirects=True)
    assert r.status_code == 200
    flashes = re.findall(r'<div class="flash (ok|err)">(.*?)</div>', r.text)
    if expect_ok:
        assert flashes and flashes[0][0] == "ok", f"{name} failed: {flashes}"
    else:
        assert flashes and flashes[0][0] == "err", f"{name} unexpectedly succeeded: {flashes}"
    return flashes[0][1] if flashes else ""


def new_case(name="Test Patient", email=None, **extra):
    c = TestClient(app)
    body = {"name": name, "email": email or f"{name.replace(' ', '').lower()}@example.com", "country": "Kenya",
            "source_page": "treatment", "treatment": "Knee replacement", "destination": "India", "consent": True}
    body.update(extra)
    r = c.post("/api/public/enquiries", json=body)
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        return db.query(Case).filter_by(ref=r.json()["case_ref"]).one().id, r.json()


_READ = SessionLocal()


def case(cid) -> Case:
    _READ.rollback()  # end the previous read transaction and expire everything -> fresh data
    return _READ.get(Case, cid)


def triage_to_review(coord, cid):
    act(coord, cid, "triage_update", {"specialty": "Orthopaedics", "country": "India", "consent_confirmed": "on",
                                       "contacted": "on", "priority": "normal"})
    act(coord, cid, "upload_document", {"category": "Imaging / radiology"},
        files={"file": ("xray.pdf", b"%PDF-1.4 x", "application/pdf")})
    act(coord, cid, "send_to_review")


def owner_client(cid):
    return login(case(cid).owner.email)


def test_full_happy_path(started):
    cid, resp = new_case("Happy Path")
    assert resp["patient_status"] == "Received"
    c = case(cid)
    assert c.step == 2 and c.owner is not None and "AI agent" in c.ai_summary

    coord = owner_client(cid)
    # Cannot skip triage
    act(coord, cid, "send_to_review", expect_ok=False)
    triage_to_review(coord, cid)
    assert case(cid).step == 3

    doctor = login("doctor@wcg.local")
    act(doctor, cid, "clinical_review", {"decision": "approve", "notes": "ok"})
    assert case(cid).step == 4

    with SessionLocal() as db:
        hs = [h.id for h in db.query(Hospital).order_by(Hospital.id).limit(3)]
    act(coord, cid, "submit_to_hospitals", {"hospital_ids": [str(hs[0]), str(hs[1])]})
    c = case(cid)
    assert len(c.submissions) == 2
    # Hospital partner responds through its own portal
    partner = login("partner@apollo.example")
    sub = next(s for s in c.submissions if s.hospital_id == hs[0])
    r = partner.post(f"/cases/{cid}/act/hospital_partner_response",
                     data={"submission_id": sub.id, "status": "review_completed", "notes": "Can treat"})
    assert r.status_code in (200, 303)
    assert "Can treat" in partner.get("/hospital-portal").text
    other = next(s for s in c.submissions if s.hospital_id == hs[1])
    act(coord, cid, "hospital_response", {"submission_id": other.id, "status": "review_completed"})

    # Only one quote -> cannot send to QC (min 2)
    quote = {"line_desc": ["Package", "WCG fee"], "line_cat": ["hospital", "wcg_fee"],
             "line_type": ["confirmed", "confirmed"], "line_amount": ["5000", "500"], "currency": "USD"}
    act(coord, cid, "save_quotation", {"hospital_id": hs[0], **quote})
    act(coord, cid, "submit_for_qc", expect_ok=False)
    act(coord, cid, "save_quotation", {"hospital_id": hs[1], **quote})
    act(coord, cid, "submit_for_qc")
    assert case(cid).step == 5

    fin = login("finance@wcg.local")
    act(fin, cid, "publish_options", expect_ok=False)  # quotes not QC'd yet
    for q in case(cid).quotations:
        act(fin, cid, "qc_quote", {"quotation_id": q.id, "decision": "approve"})
    act(fin, cid, "publish_options")
    c = case(cid)
    assert c.step == 6 and c.decision_due_at is not None

    act(coord, cid, "send_reminder", {"channel": "email"})
    act(coord, cid, "patient_accepts", {"quotation_id": c.quotations[0].id})
    assert case(cid).step == 7

    act(fin, cid, "confirm_booking", expect_ok=False)
    act(fin, cid, "confirm_hospital", {"confirmation_ref": "LETTER-1"})
    act(fin, cid, "record_payment", {"kind": "deposit", "amount": "1000", "reference": "TT1"})
    act(fin, cid, "confirm_booking", expect_ok=False)  # deposit not verified
    act(fin, cid, "verify_payment", {"payment_id": case(cid).payments[0].id})
    act(fin, cid, "confirm_booking")
    assert case(cid).step == 8

    act(coord, cid, "start_treatment", expect_ok=False)
    with SessionLocal() as db:
        from app.models import User
        local = db.query(User).filter_by(role="local_coordinator").first()
    act(coord, cid, "update_travel", {**{f"item_{k}": "done" for k in
                                         ["invitation_letter", "visa", "flights", "stay", "pickup", "admission"]},
                                      "item_caregiver": "na", "item_accessibility": "na",
                                      "item_interpreter": "na", "arrival_date": "2026-12-01",
                                      "local_coordinator_id": local.id})
    act(coord, cid, "start_treatment")
    assert case(cid).step == 9

    lc = login("local@wcg.local")
    act(lc, cid, "treatment_update", {"kind": "daily", "text": "Surgery went well"})
    act(lc, cid, "treatment_update", {"kind": "complication", "text": "Mild fever"})
    assert case(cid).priority == "urgent"
    act(lc, cid, "mark_discharged", {"discharge_date": "2026-12-08"})
    assert case(cid).step == 10

    act(coord, cid, "start_followup", expect_ok=False)
    act(coord, cid, "upload_document", {"category": "Discharge summary"},
        files={"file": ("discharge.pdf", b"%PDF discharge", "application/pdf")})
    act(coord, cid, "reconcile_billing", {"final_bill_amount": "5100", "billing_reconciled": "on"})
    act(coord, cid, "start_followup")
    c = case(cid)
    assert c.step == 11 and len(c.followups) == 2
    act(coord, cid, "ready_to_close", expect_ok=False)
    for fu in c.followups:
        act(coord, cid, "complete_followup", {"followup_id": fu.id, "notes": "Recovering well"})
    act(coord, cid, "ready_to_close")
    assert case(cid).step == 12

    act(fin, cid, "close_completed", {"feedback_rating": "5", "outcome": "Successful"}, expect_ok=False)
    act(fin, cid, "raise_invoice", {"amount": "500"})
    act(fin, cid, "close_completed", {"feedback_rating": "5", "outcome": "Successful", "feedback_comment": "Great"})
    c = case(cid)
    assert c.is_closed and c.closure_type == "completed"

    # Every status change is in the audit trail
    with SessionLocal() as db:
        steps = db.query(AuditLog).filter_by(case_id=cid, action="step_changed").count()
    assert steps >= 12


def test_unsuitable_closes_with_referral(started):
    cid, _ = new_case("Unsuitable Case")
    coord = owner_client(cid)
    triage_to_review(coord, cid)
    doctor = login("doctor@wcg.local")
    act(doctor, cid, "clinical_review", {"decision": "unsuitable"}, expect_ok=False)  # notes required
    act(doctor, cid, "clinical_review", {"decision": "unsuitable", "notes": "Not a candidate"})
    c = case(cid)
    assert c.is_closed and c.closure_type == "referral"
    assert any("not able to arrange" in m.body for m in c.messages)


def test_more_info_returns_to_triage(started):
    cid, _ = new_case("More Info")
    coord = owner_client(cid)
    triage_to_review(coord, cid)
    doctor = login("doctor@wcg.local")
    act(doctor, cid, "clinical_review", {"decision": "more_info", "notes": "Need biopsy",
                                         "categories": ["Pathology / biopsy"]})
    c = case(cid)
    assert c.step == 2 and c.missing_docs == ["Pathology / biopsy"]
    act(coord, cid, "send_to_review", expect_ok=False)
    act(coord, cid, "upload_document", {"category": "Pathology / biopsy"},
        files={"file": ("bx.pdf", b"%PDF bx", "application/pdf")})
    act(coord, cid, "send_to_review")
    assert case(cid).step == 3


def test_no_reply_closes_as_lost_and_sla_escalates(started):
    cid, _ = new_case("Silent Patient")
    with SessionLocal() as db:
        c = db.get(Case, cid)
        c.sla_due_at = utcnow() - timedelta(hours=1)
        db.commit()
        run_escalations(db)
        c = db.get(Case, cid)
        assert c.escalated
        # Jump to step 6 with an expired decision window
        c.step, c.decision_due_at = 6, utcnow() - timedelta(minutes=1)
        db.commit()
        run_escalations(db)
        c = db.get(Case, cid)
        assert c.is_closed and c.closure_type == "lost" and "No reply after" in c.closed_reason


def test_returning_patient_gets_new_case_same_profile(started):
    cid1, r1 = new_case("Returning Person", email="ret@example.com")
    cid2, r2 = new_case("Returning Person", email="RET@example.com", source_page="returning")
    assert r2["returning_patient"] is True and cid1 != cid2
    with SessionLocal() as db:
        assert db.query(Patient).filter(Patient.email.ilike("ret@example.com")).count() == 1


def test_rbac(started):
    cid, _ = new_case("Rbac Case")
    c = case(cid)
    other_email = "coord2@wcg.local" if c.owner.email == "coord1@wcg.local" else "coord1@wcg.local"
    other = login(other_email)
    assert other.get(f"/cases/{cid}").status_code == 403
    assert other.post(f"/cases/{cid}/act/triage_update", data={"specialty": "X"}).status_code == 403
    # Physician cannot see a case that is not in review
    doctor = login("doctor@wcg.local")
    assert doctor.get(f"/cases/{cid}").status_code == 403
    # Finance sees the case but not clinical data
    fin = login("finance@wcg.local")
    page = fin.get(f"/cases/{cid}").text
    assert "Case summary" not in page and "Medical records" not in page
    # Manager cannot make the clinical decision
    owner = owner_client(cid)
    triage_to_review(owner, cid)
    mgr = login("manager@wcg.local")
    act(mgr, cid, "clinical_review", {"decision": "approve"}, expect_ok=False)
    # Hospital partner cannot open the staff case page or other hospitals' cases
    partner = login("partner@apollo.example")
    assert partner.get(f"/cases/{cid}").status_code == 403
    # Unauthenticated API
    assert TestClient(app).get("/api/cases").status_code == 401
    # Admin-only pages
    assert owner.get("/users").status_code == 403


def test_hold_blocks_workflow(started):
    cid, _ = new_case("Hold Case")
    coord = owner_client(cid)
    act(coord, cid, "put_on_hold", {"hold_status": "Patient Not Responding", "reason": "3 calls"})
    act(coord, cid, "triage_update", {"specialty": "Cardiology"}, expect_ok=False)
    act(coord, cid, "resume")
    act(coord, cid, "triage_update", {"specialty": "Cardiology"})


def test_api_actions(started):
    cid, _ = new_case("Api Case")
    coord = owner_client(cid)
    r = coord.post(f"/api/cases/{cid}/actions/triage_update", json={"specialty": "Cardiology", "contacted": True})
    assert r.status_code == 200 and r.json()["case"]["specialty"] == "Cardiology"
    r = coord.post(f"/api/cases/{cid}/actions/send_to_review", json={})
    assert r.status_code == 409


def test_pages_render(started):
    admin = login("admin@wcg.local")
    for url in ["/", "/enquiries", "/enquiries/new", "/patients", "/cases", "/cases?view=all", "/hospitals",
                "/tasks", "/tasks?view=all", "/finance", "/notifications", "/users", "/settings", "/audit"]:
        r = admin.get(url)
        assert r.status_code == 200, url
    with SessionLocal() as db:
        for c in db.query(Case).all():
            assert admin.get(f"/cases/{c.id}").status_code == 200
        p = db.query(Patient).first()
    assert admin.get(f"/patients/{p.id}").status_code == 200
    for role_email in ["manager@wcg.local", "coord1@wcg.local", "doctor@wcg.local", "finance@wcg.local",
                       "local@wcg.local"]:
        assert login(role_email).get("/").status_code == 200
    assert TestClient(app).get("/enquire?source=cost_estimator").status_code == 200


# ------------------------------------------------------------------ patient portal (separate app)
from app.models import Consultation, Document, Message, Quotation  # noqa: E402
from patient_portal.main import app as patient_app  # noqa: E402

PATIENT_PW = "patient-pass-1"


def portal():
    return TestClient(patient_app)


def activate_patient(cid, password=PATIENT_PW):
    """Open the activation link from the enquiry confirmation and set a password; returns a signed-in client."""
    c = case(cid)
    token = c.patient.activation_token
    confirmation = next(m for m in c.messages if m.subject == "We received your enquiry")
    assert f"/activate/{token}" in confirmation.body  # the link is in the patient's confirmation message
    p = portal()
    assert p.get(f"/activate/{token}").status_code == 200
    r = p.post(f"/activate/{token}", data={"password": password, "confirm": password}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    return p


def patient_flash(r):
    return re.findall(r'<div class="flash (ok|err)">(.*?)</div>', r.text)


def patient_act(p, ref, action, data=None, ok=True):
    r = p.post(f"/cases/{ref}/{action}", data=data or {}, follow_redirects=True)
    flashes = patient_flash(r)
    assert flashes and flashes[0][0] == ("ok" if ok else "err"), f"{action}: {flashes}"
    return r


def to_options(cid):
    """Staff side: drive a case from triage to options shared with the patient (step 6)."""
    coord = owner_client(cid)
    triage_to_review(coord, cid)
    act(login("doctor@wcg.local"), cid, "clinical_review", {"decision": "approve", "notes": "ok"})
    with SessionLocal() as db:
        hs = [h.id for h in db.query(Hospital).order_by(Hospital.id).limit(2)]
    act(coord, cid, "submit_to_hospitals", {"hospital_ids": [str(h) for h in hs]})
    quote = {"line_desc": ["Knee package"], "line_cat": ["hospital"], "line_type": ["confirmed"],
             "line_amount": ["4321"], "currency": "USD", "valid_until": "2099-12-31"}
    for h in hs:
        act(coord, cid, "save_quotation", {"hospital_id": h, **quote})
    act(coord, cid, "submit_for_qc")
    fin = login("finance@wcg.local")
    for q in case(cid).quotations:
        act(fin, cid, "qc_quote", {"quotation_id": q.id, "decision": "approve"})
    act(fin, cid, "publish_options")
    assert case(cid).step == 6
    return coord, fin


def test_patient_activation_and_tracking(started):
    cid, resp = new_case("Portal Patient", email="Portal.Patient@example.com")
    ref = resp["case_ref"]
    token = case(cid).patient.activation_token
    # Old admin-portal activation links forward to the patient portal.
    r = TestClient(app).get(f"/activate/{token}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith(f"/activate/{token}")

    bad = portal().post(f"/activate/{token}", data={"password": "short", "confirm": "short"})
    assert bad.status_code == 400
    p = activate_patient(cid)
    assert case(cid).patient.account_activated and case(cid).patient.activated_at
    assert portal().get(f"/activate/{token}").status_code == 404  # links are single-use

    home = p.get("/").text
    assert ref in home and "Received" in home
    page = p.get(f"/cases/{ref}")
    assert page.status_code == 200 and '<div class="stage cur">Received</div>' in page.text

    # Sign in again with email (any case) and password.
    assert portal().post("/login", data={"email": "portal.patient@example.com", "password": "wrong-pass"}).status_code == 401
    p2 = portal()
    r = p2.post("/login", data={"email": "PORTAL.patient@example.com", "password": PATIENT_PW}, follow_redirects=False)
    assert r.status_code == 303

    coord = owner_client(cid)
    act(coord, cid, "add_note", {"text": "INTERNAL-ONLY-NOTE"})
    act(coord, cid, "log_contact", {"channel": "phone", "body": "STAFF-CALL-SUMMARY"})
    triage_to_review(coord, cid)
    page = p2.get(f"/cases/{ref}").text
    assert '<div class="stage cur">Under review</div>' in page
    assert "INTERNAL-ONLY-NOTE" not in page and "STAFF-CALL-SUMMARY" not in page

    other_cid, other = new_case("Other Person")
    assert p2.get(f"/cases/{other['case_ref']}").status_code == 404
    with SessionLocal() as db:
        assert db.query(AuditLog).filter_by(case_id=cid, action="patient_portal_view").count() == 2
    p2.post("/logout")
    assert p2.get("/", follow_redirects=False).status_code == 303


def test_patient_uploads_records_and_messages(started):
    cid, resp = new_case("Upload Patient")
    ref = resp["case_ref"]
    p = activate_patient(cid)
    coord = owner_client(cid)
    act(coord, cid, "request_records", {"categories": ["Pathology / biopsy", "Imaging / radiology"]})
    assert "Pathology / biopsy" in p.get(f"/cases/{ref}").text

    r = p.post(f"/cases/{ref}/upload", data={"category": "Pathology / biopsy"},
               files={"file": ("biopsy.pdf", b"%PDF-1.4 biopsy", "application/pdf")}, follow_redirects=True)
    assert patient_flash(r)[0][0] == "ok" and "pending check" in r.text
    r = p.post(f"/cases/{ref}/upload", data={"category": "Imaging / radiology"},
               files={"file": ("scan.pdf", b"%PDF-1.4 scan", "application/pdf")}, follow_redirects=True)
    r = p.post(f"/cases/{ref}/upload", data={"category": "Not a category"},
               files={"file": ("x.pdf", b"x", "application/pdf")}, follow_redirects=True)
    assert patient_flash(r)[0][0] == "err"
    c = case(cid)
    assert c.missing_docs == []
    docs = [d for d in c.documents if d.uploaded_by_patient]
    assert len(docs) == 2 and all(d.review_status == "pending" for d in docs)
    assert any("all requested documents received" in n for n in notifications_for(c.owner_id))

    # Staff marks one for clarification; the patient sees it.
    act(coord, cid, "review_document", {"document_id": docs[0].id, "review_status": "clarification"})
    assert "clarification required" in p.get(f"/cases/{ref}").text

    # Two-way messages: the patient writes, the coordinator answers through the portal channel.
    patient_act(p, ref, "message", {"body": "Can my wife travel with me?"})
    act(coord, cid, "log_contact", {"channel": "portal", "direction": "out", "subject": "Reply",
                                    "body": "Yes, we will arrange a caregiver visa letter."})
    page = p.get(f"/cases/{ref}").text
    assert "Can my wife travel with me?" in page and "caregiver visa letter" in page
    assert any("new message from" in n for n in notifications_for(case(cid).owner_id))


def notifications_for(user_id):
    from app.models import StaffNotification
    with SessionLocal() as db:
        return [n.text for n in db.query(StaffNotification).filter_by(user_id=user_id)]


def test_patient_chooses_option_or_asks_for_changes(started):
    cid, resp = new_case("Decider One")
    ref = resp["case_ref"]
    p = activate_patient(cid)
    page = p.get(f"/cases/{ref}").text
    assert "Knee package" not in page  # nothing shown before finance publishes
    to_options(cid)
    page = p.get(f"/cases/{ref}").text
    assert '<div class="stage cur">Options ready</div>' in page and "Choose this option" in page
    q = case(cid).quotations[1]
    patient_act(p, ref, "choose", {"quotation_id": q.id})
    c = case(cid)
    assert c.step == 7 and c.selected_quotation_id == q.id
    assert sorted(x.status for x in c.quotations) == ["Accepted", "Declined"]
    patient_act(p, ref, "choose", {"quotation_id": q.id}, ok=False)  # cannot choose twice

    cid2, resp2 = new_case("Decider Two")
    p2 = activate_patient(cid2)
    to_options(cid2)
    patient_act(p2, resp2["case_ref"], "changes", {"notes": "Prefer a hospital in Turkey"})
    c2 = case(cid2)
    assert c2.step == 4 and all(x.status == "Revised" for x in c2.quotations)
    assert any("Prefer a hospital in Turkey" in n.text for n in c2.notes)

    cid3, resp3 = new_case("Decider Three")
    p3 = activate_patient(cid3)
    to_options(cid3)
    patient_act(p3, resp3["case_ref"], "decline", {"reason": "Too expensive"})
    c3 = case(cid3)
    assert c3.is_closed and c3.closure_type == "not_proceeding"
    assert all(x.status == "Declined" for x in c3.quotations)


def test_patient_pause_withdraw_and_consultation(started):
    cid, resp = new_case("Pause Patient")
    ref = resp["case_ref"]
    p = activate_patient(cid)
    patient_act(p, ref, "pause", {"reason": "Family matters"})
    assert case(cid).hold_status == "On Hold"
    patient_act(p, ref, "message", {"body": "hello"})  # messaging still works while paused
    patient_act(p, ref, "consultation", {"details": "x"}, ok=False)  # but not new requests
    patient_act(p, ref, "resume")
    coord = owner_client(cid)
    act(coord, cid, "resume")
    assert not case(cid).on_hold

    patient_act(p, ref, "consultation", {"specialty": "Orthopaedics", "preferred": "2099-01-10T10:00",
                                         "details": "Second opinion on surgery"})
    patient_act(p, ref, "consultation", {"details": "again"}, ok=False)  # one open request at a time
    c = case(cid).consultations[0]
    assert c.requested_by_patient and c.doctor_name == "To be confirmed" and c.status == "requested"
    act(coord, cid, "update_consultation", {"consultation_id": c.id, "doctor_name": "Dr. Rao", "fee": "150",
                                            "payment_status": "pending", "status": "requested"})
    act(login("finance@wcg.local"), cid, "update_consultation",
        {"consultation_id": c.id, "payment_status": "paid", "status": "confirmed", "appointment_at": "2099-01-10T10:00"})
    subjects = [m.subject for m in case(cid).messages]
    for s in ("Consultation request received", "Consultation payment pending", "Consultation payment received",
              "Consultation appointment confirmed"):
        assert s in subjects, s
    page = p.get(f"/cases/{ref}").text
    assert "Dr. Rao" in page and "confirmed" in page

    patient_act(p, ref, "withdraw", {"reason": "Treated locally"})
    c = case(cid)
    assert c.is_closed and c.closure_type == "not_proceeding" and "Treated locally" in c.closed_reason
    patient_act(p, ref, "message", {"body": "late"}, ok=False)


def test_direct_registration_and_returning_enquiries(started):
    p = portal()
    r = p.post("/register", data={"name": "Direct Patient", "email": "direct@example.com", "consent": "1"})
    assert r.status_code == 200 and "/activate/" in r.text
    token = re.search(r'/activate/([\w-]+)"', r.text).group(1)
    assert p.post(f"/activate/{token}", data={"password": PATIENT_PW, "confirm": PATIENT_PW},
                  follow_redirects=False).status_code == 303
    assert "No requests yet" in p.get("/").text
    # Registering again with the same email never creates a duplicate profile.
    portal().post("/register", data={"name": "Someone", "email": "DIRECT@example.com", "consent": "1"})
    with SessionLocal() as db:
        assert db.query(Patient).filter(Patient.email.ilike("direct@example.com")).count() == 1

    r = p.post("/enquiries/new", data={"treatment": "Health check-up", "destination": "Thailand", "consent": "1"},
               follow_redirects=True)
    assert patient_flash(r)[0][0] == "ok"
    r = p.post("/enquiries/new", data={"treatment": "Dental implants", "destination": "Turkey", "consent": "1"},
               follow_redirects=True)
    with SessionLocal() as db:
        patient = db.query(Patient).filter(Patient.email == "direct@example.com").one()
        assert len(patient.cases) == 2 and patient.registered_directly
        assert sorted(e.source_page for e in patient.enquiries) == ["homepage", "returning"]
        assert all(e.channel == "patient_portal" for e in patient.enquiries)
    assert "Dental implants" in p.get("/").text

    # Forgot password: same answer for unknown emails, and the new link works.
    assert "If an account exists" in portal().post("/forgot", data={"email": "nobody@example.com"}).text
    portal().post("/forgot", data={"email": "direct@example.com"})
    with SessionLocal() as db:
        token = db.query(Patient).filter(Patient.email == "direct@example.com").one().activation_token
    q = portal()
    q.post(f"/activate/{token}", data={"password": "another-pass-2", "confirm": "another-pass-2"})
    assert p.get("/", follow_redirects=False).status_code == 303  # old session ended by the password change
    assert q.get("/").status_code == 200


def test_destination_change_and_quote_expiry(started):
    cid, resp = new_case("Mover Patient")
    coord, fin = to_options(cid)
    act(coord, cid, "change_destination", {"country": "Turkey", "reason": "Patient prefers Istanbul"})
    c = case(cid)
    assert c.step == 4 and c.country == "Turkey" and all(q.status == "Revised" for q in c.quotations)
    assert "Your preferences were updated" in [m.subject for m in c.messages]

    cid2, _ = new_case("Expiry Patient")
    to_options(cid2)
    with SessionLocal() as db:
        for q in db.query(Quotation).filter_by(case_id=cid2):
            q.valid_until = "2020-01-01"
        db.commit()
        counts = run_escalations(db)
    assert counts["quotes_expired"] == 2
    assert all(q.status == "Expired" for q in case(cid2).quotations)


def test_hospital_review_completed_creates_pricing_placeholder(started):
    cid, _ = new_case("Pricing Patient")
    coord = owner_client(cid)
    triage_to_review(coord, cid)
    act(login("doctor@wcg.local"), cid, "clinical_review", {"decision": "approve", "notes": "ok"})
    with SessionLocal() as db:
        h = db.query(Hospital).order_by(Hospital.id).first().id
    act(coord, cid, "submit_to_hospitals", {"hospital_ids": [str(h)]})
    sub = case(cid).submissions[0]
    act(coord, cid, "hospital_response", {"submission_id": sub.id, "status": "review_completed"})
    qs = case(cid).quotations
    assert len(qs) == 1 and qs[0].status == "Awaiting Hospital Pricing"
    assert "Hospital review update" in [m.subject for m in case(cid).messages]
    act(coord, cid, "save_quotation", {"hospital_id": h, "line_desc": ["Package"], "line_cat": ["hospital"],
                                       "line_type": ["confirmed"], "line_amount": ["100"]})
    qs = case(cid).quotations
    assert len(qs) == 1 and qs[0].status == "Draft" and qs[0].total == 100


def test_cross_site_posts_blocked(started):
    evil = {"Origin": "https://evil.example"}
    r = TestClient(app).post("/login", data={"email": "manager@wcg.local", "password": PW}, headers=evil)
    assert r.status_code == 403
    assert portal().post("/login", data={"email": "x@example.com", "password": "x"}, headers=evil).status_code == 403
    # The website posts enquiries cross-origin on purpose.
    r = TestClient(app).post("/api/public/enquiries", headers=evil, json={
        "name": "Cross Origin", "email": "cross@example.com", "source_page": "homepage", "consent": True})
    assert r.status_code == 201
    same = {"Origin": "http://testserver"}
    r = TestClient(app).post("/login", data={"email": "manager@wcg.local", "password": PW}, headers=same,
                             follow_redirects=False)
    assert r.status_code == 303


def test_reports_page(started):
    page = login("manager@wcg.local").get("/reports?period=all")
    assert page.status_code == 200 and "Enquiries by entry point" in page.text and "Hospital performance" in page.text
    assert login("coord1@wcg.local").get("/reports").status_code == 403


def test_long_form_values_are_stored(started):
    """PostgreSQL enforces column sizes. Staff forms without a length limit are trimmed to fit instead of
    failing; the public intake API keeps validating lengths (422) as before."""
    r = TestClient(app).post("/api/public/enquiries", json={"name": "L" * 400, "email": "x@example.com",
                                                            "source_page": "homepage", "consent": True})
    assert r.status_code == 422
    cid, _ = new_case("Long Values")
    coord = owner_client(cid)
    act(coord, cid, "add_task", {"title": "T" * 400})
    assert len(case(cid).tasks[0].title) == 255


def test_ai_summary_replaces_draft_and_never_sends_contact_details(started):
    """Step 1 AI agent: with a (fake) Claude client the draft is replaced; refusals keep the draft."""
    from types import SimpleNamespace

    from app import ai_summary

    sent = {}

    class FakeMessages:
        def __init__(self, stop_reason="end_turn"):
            self.stop_reason = stop_reason

        def create(self, **kwargs):
            sent.update(kwargs)
            return SimpleNamespace(stop_reason=self.stop_reason,
                                   content=[SimpleNamespace(type="text", text="Request: knee replacement.")])

    cid, _ = new_case("Summary Patient", email="summary.patient@example.com", phone="+1 555 0100",
                      message="Pain for two years, would like surgery in March")
    draft = case(cid).ai_summary
    old = ai_summary._client
    try:
        ai_summary._client = SimpleNamespace(beta=SimpleNamespace(messages=FakeMessages("refusal")))
        ai_summary._run(cid)
        assert case(cid).ai_summary == draft  # declined -> keep the deterministic draft
        ai_summary._client = SimpleNamespace(beta=SimpleNamespace(messages=FakeMessages()))
        ai_summary._run(cid)
    finally:
        ai_summary._client = old
    assert case(cid).ai_summary.startswith(ai_summary.PREFIX) and "knee replacement" in case(cid).ai_summary
    prompt = sent["messages"][0]["content"]
    assert "surgery in March" in prompt
    assert "Summary Patient" not in prompt and "summary.patient@example.com" not in prompt and "555" not in prompt
    assert sent["model"] == "claude-opus-5-5"
