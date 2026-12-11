"""End-to-end tests for the Keycloak-authenticated Next.js Patient Portal API in wcg-admin-portal."""

import json
import time
import uuid

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import jwt
from jwt.algorithms import RSAAlgorithm

from app import config
from app.keycloak_auth import set_jwks_override
from app.main import app

client = TestClient(app)

_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUBLIC_JWK = json.loads(RSAAlgorithm.to_jwk(_PRIVATE_KEY.public_key()))
_PUBLIC_JWK["kid"] = "admin-portal-kc-test"
_PUBLIC_JWK["use"] = "sig"
_PUBLIC_JWK["alg"] = "RS256"


def _make_jwt(email: str, name: str = "Test Patient", roles=("patient",)) -> str:
    now = int(time.time())
    parts = name.split(" ", 1)
    payload = {
        "sub": f"kc-sub-{uuid.uuid4().hex[:8]}",
        "iss": config.KEYCLOAK_ISSUER,
        "aud": [config.KEYCLOAK_AUDIENCE, "account"],
        "azp": config.KEYCLOAK_AUDIENCE,
        "iat": now,
        "exp": now + 900,
        "email": email,
        "email_verified": True,
        "given_name": parts[0],
        "family_name": parts[1] if len(parts) > 1 else "",
        "name": name,
        "realm_access": {"roles": list(roles)},
    }
    return jwt.encode(payload, _PRIVATE_KEY, algorithm="RS256", headers={"kid": "admin-portal-kc-test"})


def setup_function():
    set_jwks_override({"keys": [_PUBLIC_JWK]})


def teardown_function():
    set_jwks_override(None)


def test_two_way_patient_portal_and_admin_sync():
    tag = uuid.uuid4().hex[:8]
    phone_suffix = str(int(tag, 16))[-8:].zfill(8)
    patient_email = f"sync.patient.{tag}@example.com"
    other_email = f"other.patient.{tag}@example.com"
    ext_ref = f"WCG-20261209-{tag[:4].upper()}"

    # 1. Website submits enquiry via public intake API
    headers_intake = {"X-Intake-Key": config.INTAKE_API_KEY} if config.INTAKE_API_KEY else {}
    enq_res = client.post(
        "/api/public/enquiries",
        json={
            "name": "Maya Patel",
            "email": patient_email,
            "phone": f"+4477{phone_suffix}",
            "country": "GB",
            "source_page": "homepage",
            "treatment": "Cardiac Valve Repair",
            "destination": "Turkey",
            "message": "Seeking specialist review.",
            "consent": True,
            "external_ref": ext_ref,
        },
        headers=headers_intake,
    )
    assert enq_res.status_code == 201, enq_res.text
    admin_case_ref = enq_res.json()["case_ref"]

    # 2. Patient signs in with Keycloak JWT and loads Dashboard (resolving via website external_ref too!)
    maya_headers = {"Authorization": f"Bearer {_make_jwt(patient_email, 'Maya Patel')}"}
    dash_res = client.get(f"/api/wecure/portal/dashboard?case_id={ext_ref}", headers=maya_headers)
    assert dash_res.status_code == 200, dash_res.text
    dash = dash_res.json()
    assert dash["has_cases"] is True
    assert dash["active_case"]["case_id"] == admin_case_ref
    assert dash["active_case"]["procedure_or_diagnosis"] == "Cardiac Valve Repair"

    # 3. Patient uploads a document -> appears in documents list & can be downloaded & deleted
    up_res = client.post(
        f"/api/wecure/portal/cases/{admin_case_ref}/documents",
        files={"file": ("ecg_report.pdf", b"%PDF-1.4 ecg data", "application/pdf")},
        headers=maya_headers,
    )
    assert up_res.status_code == 200, up_res.text
    docs_res = client.get(f"/api/wecure/portal/cases/{admin_case_ref}/documents", headers=maya_headers)
    assert docs_res.status_code == 200
    ecg_doc = next(d for d in docs_res.json()["documents"] if d["filename"] == "ecg_report.pdf")
    assert ecg_doc["downloadable"] is True

    dl_res = client.get(
        f"/api/wecure/portal/cases/{admin_case_ref}/documents/{ecg_doc['id']}/download",
        headers=maya_headers,
    )
    assert dl_res.status_code == 200
    assert dl_res.content == b"%PDF-1.4 ecg data"

    # 4. Patient sends a message -> appears in messages thread (visible to coordinator too!)
    msg_post = client.post(
        f"/api/wecure/portal/cases/{admin_case_ref}/messages",
        json={"body": "Hello coordinator, I uploaded my ECG report."},
        headers=maya_headers,
    )
    assert msg_post.status_code == 201, msg_post.text

    msgs_res = client.get(f"/api/wecure/portal/cases/{admin_case_ref}/messages", headers=maya_headers)
    assert msgs_res.status_code == 200
    assert any("ECG report" in m["body"] for m in msgs_res.json()["messages"])

    # 5. Journey, Appointments, Travel endpoints all return 200
    assert client.get(f"/api/wecure/portal/cases/{admin_case_ref}/journey", headers=maya_headers).status_code == 200
    assert client.get(f"/api/wecure/portal/cases/{admin_case_ref}/appointments", headers=maya_headers).status_code == 200
    assert client.get(f"/api/wecure/portal/cases/{admin_case_ref}/travel", headers=maya_headers).status_code == 200

    # 6. Strict patient isolation: another Keycloak patient gets 404
    other_headers = {"Authorization": f"Bearer {_make_jwt(other_email, 'Stranger User')}"}
    assert client.get(f"/api/wecure/portal/cases/{admin_case_ref}/messages", headers=other_headers).status_code == 404
    assert client.delete(f"/api/wecure/portal/cases/{admin_case_ref}/documents/{ecg_doc['id']}", headers=other_headers).status_code == 404

    # 7. Owner deletes uploaded document
    del_res = client.delete(
        f"/api/wecure/portal/cases/{admin_case_ref}/documents/{ecg_doc['id']}",
        headers=maya_headers,
    )
    assert del_res.status_code == 200
    assert all(d["id"] != ecg_doc["id"] for d in del_res.json()["documents"])


def test_quotations_unread_messages_and_consultations():
    from sqlalchemy import select
    from app.db import SessionLocal
    from app.models import Case, Hospital, Quotation, QuoteLine

    tag = uuid.uuid4().hex[:8]
    phone_suffix = str(int(tag, 16))[-8:].zfill(8)
    patient_email = f"phase1.patient.{tag}@example.com"
    headers_intake = {"X-Intake-Key": config.INTAKE_API_KEY} if config.INTAKE_API_KEY else {}
    enq_res = client.post(
        "/api/public/enquiries",
        json={
            "name": "Amina Hassan",
            "email": patient_email,
            "phone": f"+9715{phone_suffix}",
            "country": "AE",
            "source_page": "homepage",
            "treatment": "Knee Replacement",
            "destination": "India",
            "consent": True,
        },
        headers=headers_intake,
    )
    assert enq_res.status_code == 201, enq_res.text
    case_ref = enq_res.json()["case_ref"]
    auth_headers = {"Authorization": f"Bearer {_make_jwt(patient_email, 'Amina Hassan')}"}

    # 1. Initial welcome/ack outbound message should count as unread until marked read
    msgs_before = client.get(f"/api/wecure/portal/cases/{case_ref}/messages", headers=auth_headers)
    assert msgs_before.status_code == 200
    unread_before = msgs_before.json()["unread_count"]
    assert unread_before >= 1

    read_res = client.patch(f"/api/wecure/portal/cases/{case_ref}/messages/read", headers=auth_headers)
    assert read_res.status_code == 200
    assert read_res.json()["updated_count"] == unread_before

    dash_after_read = client.get(f"/api/wecure/portal/dashboard?case_id={case_ref}", headers=auth_headers)
    assert dash_after_read.status_code == 200
    assert dash_after_read.json()["badges"]["unread_messages_count"] == 0

    # 2. Seed a shared hospital quotation at step 6 and verify patient can view & accept it
    with SessionLocal() as db:
        case = db.scalar(select(Case).where(Case.ref == case_ref))
        hosp = db.scalar(select(Hospital).limit(1))
        if not hosp:
            hosp = Hospital(name="Apollo Hospitals", city="New Delhi", country="India", accreditation="JCI")
            db.add(hosp)
            db.flush()
        case.step = 6
        case.status = "Options Shared"
        q = Quotation(
            ref=f"Q-{tag[:4].upper()}",
            case_id=case.id,
            hospital_id=hosp.id,
            status="Shared with Patient",
            currency="USD",
            valid_until="2027-01-31",
            inclusions="Surgery, 5-day private room, airport pickup",
            exclusions="Flights",
        )
        db.add(q)
        db.flush()
        db.add(QuoteLine(quotation_id=q.id, description="Knee Replacement Package", category="hospital", amount=8500))
        db.commit()
        q_id = q.id

    dash_q = client.get(f"/api/wecure/portal/dashboard?case_id={case_ref}", headers=auth_headers)
    assert dash_q.status_code == 200
    quotes = dash_q.json()["quotations"]
    assert len(quotes) == 1
    assert quotes[0]["id"] == q_id
    assert quotes[0]["can_accept"] is True
    assert quotes[0]["total"] == 8500.0

    acc_res = client.post(
        f"/api/wecure/portal/cases/{case_ref}/quotations/{q_id}/accept",
        headers=auth_headers,
    )
    assert acc_res.status_code == 200, acc_res.text
    acc_dash = acc_res.json()
    assert acc_dash["active_case"]["status"] == "Booking in Progress"
    assert acc_dash["quotations"][0]["is_selected"] is True
    assert acc_dash["quotations"][0]["can_accept"] is False

    # 3. Request a specialist consultation & reschedule it -> persists across GET /appointments
    req_res = client.post(
        f"/api/wecure/portal/cases/{case_ref}/appointments/request",
        json={"specialty": "Orthopaedics", "preferred_time": "Next Tuesday 3pm", "details": "Discuss implant options"},
        headers=auth_headers,
    )
    assert req_res.status_code == 201, req_res.text
    appt_id = req_res.json()["id"]

    resched_res = client.post(
        f"/api/wecure/portal/cases/{case_ref}/appointments/{appt_id}/reschedule",
        json={"preferred_time_note": "Move to Thursday 11:00 AM GMT"},
        headers=auth_headers,
    )
    assert resched_res.status_code == 200, resched_res.text

    appts_after = client.get(f"/api/wecure/portal/cases/{case_ref}/appointments", headers=auth_headers)
    assert appts_after.status_code == 200
    matched = next(a for a in appts_after.json()["upcoming"] if a["id"] == appt_id)
    assert matched["status"] == "reschedule_requested"
    assert "Thursday 11:00 AM GMT" in (matched["reschedule_note"] or "")


def test_realtime_events_auth_and_hub_delivery():
    import asyncio
    from app.realtime import RealtimeHub

    # Unauthenticated SSE endpoints must reject with 401
    assert client.get("/api/wecure/portal/events").status_code == 401
    assert client.get("/api/staff/events").status_code == 401

    # Verify strict patient/staff scoping in RealtimeHub
    async def _run():
        test_hub = RealtimeHub()
        test_hub.set_loop(asyncio.get_running_loop())
        patient_sub = test_hub.subscribe_patient(42)
        other_sub = test_hub.subscribe_patient(99)
        staff_sub = test_hub.subscribe_staff(7)

        # Prime async generators so queues are registered
        t_p = asyncio.create_task(patient_sub.__anext__())
        t_o = asyncio.create_task(other_sub.__anext__())
        t_s = asyncio.create_task(staff_sub.__anext__())
        await asyncio.sleep(0.02)

        test_hub.publish_local({"type": "message_created", "patient_id": 42, "staff_user_ids": [7], "case_id": "WCG-TEST"})
        p_evt = await asyncio.wait_for(t_p, timeout=1.0)
        s_evt = await asyncio.wait_for(t_s, timeout=1.0)
        assert p_evt["type"] == "message_created"
        assert s_evt["case_id"] == "WCG-TEST"
        assert not t_o.done()

        t_o.cancel()
        await asyncio.gather(t_o, return_exceptions=True)
        await patient_sub.aclose()
        await other_sub.aclose()
        await staff_sub.aclose()

    asyncio.run(_run())


def test_patient_notification_center():
    tag = uuid.uuid4().hex[:8]
    phone_suffix = str(int(tag, 16))[-8:].zfill(8)
    patient_email = f"notif.patient.{tag}@example.com"
    stranger_email = f"stranger.{tag}@example.com"
    headers_intake = {"X-Intake-Key": config.INTAKE_API_KEY} if config.INTAKE_API_KEY else {}

    enq_res = client.post(
        "/api/public/enquiries",
        json={
            "name": "Nadia Karim",
            "email": patient_email,
            "phone": f"+9715{phone_suffix}",
            "country": "AE",
            "source_page": "homepage",
            "treatment": "Dental Implants",
            "destination": "Turkey",
            "consent": True,
        },
        headers=headers_intake,
    )
    assert enq_res.status_code == 201, enq_res.text

    auth_headers = {"Authorization": f"Bearer {_make_jwt(patient_email, 'Nadia Karim')}"}
    stranger_headers = {"Authorization": f"Bearer {_make_jwt(stranger_email, 'Stranger')}"}

    # Initial case acknowledgement message creates a persistent patient notification
    res = client.get("/api/wecure/portal/notifications", headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["unread_count"] >= 1
    assert len(body["notifications"]) >= 1
    first_id = body["notifications"][0]["id"]

    # Stranger sees zero notifications
    s_res = client.get("/api/wecure/portal/notifications", headers=stranger_headers)
    assert s_res.status_code == 200
    assert s_res.json()["unread_count"] == 0

    # Mark single notification read
    m1 = client.patch(
        "/api/wecure/portal/notifications/read",
        json={"notification_id": first_id},
        headers=auth_headers,
    )
    assert m1.status_code == 200
    assert m1.json()["updated_count"] == 1

    # Mark all remaining read
    m_all = client.patch("/api/wecure/portal/notifications/read", json={}, headers=auth_headers)
    assert m_all.status_code == 200

    res_after = client.get("/api/wecure/portal/notifications", headers=auth_headers)
    assert res_after.status_code == 200
    assert res_after.json()["unread_count"] == 0


def test_livekit_coordinator_and_patient_call_lifecycle():
    from sqlalchemy import select
    from app.db import SessionLocal
    from app.models import CallSession, Case

    tag = uuid.uuid4().hex[:8]
    phone_suffix = str(int(tag, 16))[-8:].zfill(8)
    patient_email = f"call.patient.{tag}@example.com"
    stranger_email = f"call.stranger.{tag}@example.com"
    headers_intake = {"X-Intake-Key": config.INTAKE_API_KEY} if config.INTAKE_API_KEY else {}

    enq_res = client.post(
        "/api/public/enquiries",
        json={
            "name": "Tariq Mansoor",
            "email": patient_email,
            "phone": f"+9715{phone_suffix}",
            "country": "AE",
            "source_page": "homepage",
            "treatment": "Spine Consultation",
            "destination": "India",
            "consent": True,
        },
        headers=headers_intake,
    )
    assert enq_res.status_code == 201, enq_res.text
    case_ref = enq_res.json()["case_ref"]

    # Seed a ringing coordinator video call on the case (simulating staff_start_call)
    with SessionLocal() as db:
        case = db.scalar(select(Case).where(Case.ref == case_ref))
        cs = CallSession(
            case_id=case.id,
            call_type="coordinator_call",
            mode="video",
            room_name=f"wcg-test-{tag}",
            initiated_by_role="coordinator",
            initiated_by_user_id=case.owner_id,
            status="ringing",
            outcome_notes="Discussed travel plan",
            internal_notes="CONFIDENTIAL STAFF ONLY NOTE",
        )
        db.add(cs)
        db.commit()
        call_id = cs.id

    patient_headers = {"Authorization": f"Bearer {_make_jwt(patient_email, 'Tariq Mansoor')}"}
    stranger_headers = {"Authorization": f"Bearer {_make_jwt(stranger_email, 'Stranger')}"}

    # 1. Patient sees active ringing call (and NEVER sees internal_notes!)
    list_res = client.get(f"/api/wecure/portal/cases/{case_ref}/calls", headers=patient_headers)
    assert list_res.status_code == 200, list_res.text
    active = list_res.json()["active_calls"]
    assert len(active) == 1
    assert active[0]["id"] == call_id
    assert "internal_notes" not in active[0]
    assert "CONFIDENTIAL STAFF ONLY NOTE" not in list_res.text

    # 2. Stranger is rejected with 404
    assert client.post(f"/api/wecure/portal/cases/{case_ref}/calls/{call_id}/token", headers=stranger_headers).status_code == 404

    # 3. Patient joins call -> receives valid HS256 LiveKit JWT with roomJoin=True & roomRecord=False
    join_res = client.post(f"/api/wecure/portal/cases/{case_ref}/calls/{call_id}/token", headers=patient_headers)
    assert join_res.status_code == 200, join_res.text
    lk = join_res.json()["livekit"]
    decoded = jwt.decode(lk["token"], config.LIVEKIT_API_SECRET, algorithms=["HS256"])
    assert decoded["iss"] == config.LIVEKIT_API_KEY
    assert decoded["video"]["room"] == f"wcg-test-{tag}"
    assert decoded["video"]["roomJoin"] is True
    assert decoded["video"]["roomRecord"] is False
    assert join_res.json()["call"]["status"] == "active"


def test_scheduled_call_negotiation_loop():
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from app.db import SessionLocal
    from app.models import CallSession, Case

    tag = uuid.uuid4().hex[:8]
    phone_suffix = str(int(tag, 16))[-8:].zfill(8)
    patient_email = f"sched.patient.{tag}@example.com"
    headers_intake = {"X-Intake-Key": config.INTAKE_API_KEY} if config.INTAKE_API_KEY else {}

    enq_res = client.post(
        "/api/public/enquiries",
        json={
            "name": "Leila Nasser",
            "email": patient_email,
            "phone": f"+9715{phone_suffix}",
            "country": "AE",
            "source_page": "homepage",
            "treatment": "Cardiac Review",
            "destination": "Turkey",
            "consent": True,
        },
        headers=headers_intake,
    )
    assert enq_res.status_code == 201, enq_res.text
    case_ref = enq_res.json()["case_ref"]
    patient_headers = {"Authorization": f"Bearer {_make_jwt(patient_email, 'Leila Nasser')}"}

    # 1. Coordinator proposes a scheduled video call
    proposed_time = (datetime.now(timezone.utc) + timedelta(days=2)).replace(tzinfo=None)
    with SessionLocal() as db:
        case = db.scalar(select(Case).where(Case.ref == case_ref))
        cs = CallSession(
            case_id=case.id,
            call_type="coordinator_call",
            mode="video",
            room_name=f"wcg-sched-{tag}",
            initiated_by_role="coordinator",
            initiated_by_user_id=case.owner_id,
            status="scheduled",
            schedule_status="pending_patient",
            scheduled_at=proposed_time,
            agenda="Review hospital quotes",
        )
        db.add(cs)
        db.commit()
        call_id = cs.id

    # 2. Patient sees it in Appointments as pending_patient (can_join=False)
    appts1 = client.get(f"/api/wecure/portal/cases/{case_ref}/appointments", headers=patient_headers)
    assert appts1.status_code == 200
    item1 = next(a for a in appts1.json()["upcoming"] if a.get("call_session_id") == call_id)
    assert item1["schedule_status"] == "pending_patient"
    assert item1["can_join"] is False

    # 3. Patient requests reschedule
    rs = client.post(
        f"/api/wecure/portal/cases/{case_ref}/calls/{call_id}/reschedule",
        json={"preferred_time_note": "Friday at 16:00 GST works better"},
        headers=patient_headers,
    )
    assert rs.status_code == 200, rs.text
    assert rs.json()["call"]["schedule_status"] == "reschedule_requested"

    # 4. Coordinator proposes updated time -> resets to pending_patient
    with SessionLocal() as db:
        cs = db.get(CallSession, call_id)
        cs.scheduled_at = proposed_time + timedelta(days=1)
        cs.schedule_status = "pending_patient"
        cs.reschedule_note = ""
        db.commit()

    # 5. Patient confirms -> future call (3 days away) still has can_join=False and blocks early join with 409
    cf = client.post(
        f"/api/wecure/portal/cases/{case_ref}/calls/{call_id}/confirm",
        headers=patient_headers,
    )
    assert cf.status_code == 200, cf.text
    assert cf.json()["call"]["schedule_status"] == "confirmed"

    appts2 = client.get(f"/api/wecure/portal/cases/{case_ref}/appointments", headers=patient_headers)
    item2 = next(a for a in appts2.json()["upcoming"] if a.get("call_session_id") == call_id)
    assert item2["schedule_status"] == "confirmed"
    assert item2["can_join"] is False

    early_join = client.post(
        f"/api/wecure/portal/cases/{case_ref}/calls/{call_id}/token",
        headers=patient_headers,
    )
    assert early_join.status_code == 409

    # 6. Once within 5 minutes of scheduled_at -> can_join=True and patient can join cleanly
    with SessionLocal() as db:
        cs = db.get(CallSession, call_id)
        cs.scheduled_at = (datetime.now(timezone.utc) + timedelta(minutes=2)).replace(tzinfo=None)
        db.commit()

    appts3 = client.get(f"/api/wecure/portal/cases/{case_ref}/appointments", headers=patient_headers)
    item3 = next(a for a in appts3.json()["upcoming"] if a.get("call_session_id") == call_id)
    assert item3["can_join"] is True

    ok_join = client.post(
        f"/api/wecure/portal/cases/{case_ref}/calls/{call_id}/token",
        headers=patient_headers,
    )
    assert ok_join.status_code == 200, ok_join.text

    # 7. Patient requests a free coordinator call directly & verify no legacy /activate/ link in messages
    msgs = client.get(f"/api/wecure/portal/cases/{case_ref}/messages", headers=patient_headers)
    assert msgs.status_code == 200
    assert "/activate/" not in msgs.text

    future_iso = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    req_call = client.post(
        f"/api/wecure/portal/cases/{case_ref}/calls/request",
        json={"mode": "audio", "scheduled_at": future_iso, "agenda": "Discuss travel checklist"},
        headers=patient_headers,
    )
    assert req_call.status_code == 201, req_call.text
    assert req_call.json()["call"]["schedule_status"] == "pending_coordinator"
    assert req_call.json()["call"]["mode"] == "audio"


def test_paid_consultation_payment_gate_and_livekit_join():
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from app.actions import Form, perform
    from app.db import SessionLocal
    from app.models import Case, User

    tag = uuid.uuid4().hex[:8]
    phone_suffix = str(int(tag, 16))[-8:].zfill(8)
    patient_email = f"paid.consult.{tag}@example.com"
    headers_intake = {"X-Intake-Key": config.INTAKE_API_KEY} if config.INTAKE_API_KEY else {}

    enq_res = client.post(
        "/api/public/enquiries",
        json={
            "name": "Omar Farooq",
            "email": patient_email,
            "phone": f"+9715{phone_suffix}",
            "country": "AE",
            "source_page": "homepage",
            "treatment": "Orthopaedic Second Opinion",
            "destination": "India",
            "consent": True,
        },
        headers=headers_intake,
    )
    assert enq_res.status_code == 201, enq_res.text
    case_ref = enq_res.json()["case_ref"]
    patient_headers = {"Authorization": f"Bearer {_make_jwt(patient_email, 'Omar Farooq')}"}

    # 1. Patient requests a paid consultation
    req = client.post(
        f"/api/wecure/portal/cases/{case_ref}/appointments/request",
        json={"specialty": "Orthopaedics", "preferred_time": "Tomorrow", "details": "Review knee MRI"},
        headers=patient_headers,
    )
    assert req.status_code == 201, req.text
    consult_id = req.json()["id"]

    # Before Finance marks it paid & confirmed, call_session_id is None and can_join is False
    a1 = client.get(f"/api/wecure/portal/cases/{case_ref}/appointments", headers=patient_headers)
    c_item1 = next(a for a in a1.json()["upcoming"] if a["id"] == consult_id)
    assert c_item1["call_session_id"] is None
    assert c_item1["can_join"] is False

    # 2. Finance sets doctor, fee, marks paid + confirmed for 3 days from now -> auto-creates CallSession
    future_utc = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    with SessionLocal() as db:
        case = db.scalar(select(Case).where(Case.ref == case_ref))
        finance_user = db.scalar(select(User).where(User.role == "finance").limit(1)) or db.scalar(select(User).where(User.role == "admin").limit(1))
        perform(
            db,
            finance_user,
            case,
            "update_consultation",
            Form({
                "consultation_id": str(consult_id),
                "doctor_name": "Dr. Meera Iyer",
                "specialty": "Orthopaedics",
                "fee": "150",
                "payment_status": "paid",
                "status": "confirmed",
                "appointment_at": future_utc[:16],
                "appointment_at_utc": future_utc,
            }),
        )

    # Patient sees call_session_id populated, but can_join=False (outside 5-min window)
    a2 = client.get(f"/api/wecure/portal/cases/{case_ref}/appointments", headers=patient_headers)
    c_item2 = next(a for a in a2.json()["upcoming"] if a["id"] == consult_id)
    call_session_id = c_item2["call_session_id"]
    assert call_session_id is not None
    assert c_item2["can_join"] is False
    assert client.post(f"/api/wecure/portal/cases/{case_ref}/calls/{call_session_id}/token", headers=patient_headers).status_code == 409

    # 2b. Patient requests reschedule via linked call_session_id -> yellow reschedule banner & status reflected
    rs = client.post(
        f"/api/wecure/portal/cases/{case_ref}/calls/{call_session_id}/reschedule",
        json={"preferred_time_note": "Next Monday 15:00 IST"},
        headers=patient_headers,
    )
    assert rs.status_code == 200, rs.text
    a2b = client.get(f"/api/wecure/portal/cases/{case_ref}/appointments", headers=patient_headers)
    c_item2b = next(a for a in a2b.json()["upcoming"] if a["id"] == consult_id)
    assert c_item2b["schedule_status"] == "reschedule_requested"
    assert c_item2b["status"] == "reschedule_requested"
    assert c_item2b["reschedule_note"] == "Next Monday 15:00 IST"
    assert c_item2b["can_join"] is False

    # 3. Update consultation time to 2 minutes from now -> clears reschedule note, unlocks Join Call & mints LiveKit token
    soon_utc = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
    with SessionLocal() as db:
        case = db.scalar(select(Case).where(Case.ref == case_ref))
        finance_user = db.scalar(select(User).where(User.role == "finance").limit(1)) or db.scalar(select(User).where(User.role == "admin").limit(1))
        perform(
            db,
            finance_user,
            case,
            "update_consultation",
            Form({
                "consultation_id": str(consult_id),
                "payment_status": "paid",
                "status": "confirmed",
                "appointment_at": soon_utc[:16],
                "appointment_at_utc": soon_utc,
            }),
        )

    a3 = client.get(f"/api/wecure/portal/cases/{case_ref}/appointments", headers=patient_headers)
    c_item3 = next(a for a in a3.json()["upcoming"] if a["id"] == consult_id)
    assert c_item3["schedule_status"] == "confirmed"
    assert c_item3["status"] == "upcoming"
    assert c_item3["reschedule_note"] is None
    assert c_item3["can_join"] is True
    join_res = client.post(f"/api/wecure/portal/cases/{case_ref}/calls/{call_session_id}/token", headers=patient_headers)
    assert join_res.status_code == 200, join_res.text
    assert join_res.json()["call"]["call_type"] == "paid_consultation"







