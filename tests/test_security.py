"""Security controls: headers, sign-in lockout, sessions, redirects, uploads, activation links, intake key,
the append-only audit log and the production configuration guard. Shares the test database and helpers
with test_workflow (importing it prepares the database)."""
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from test_workflow import PW, act, activate_patient, case, login, new_case, portal

from app import config, hardening
from app.db import SessionLocal, engine
from app.main import app
from app.models import Document, Patient, User, utcnow
from app.routers import ui

STRONG = "Correct-Horse-42-Battery"


@pytest.fixture(scope="module")
def started():
    with TestClient(app) as c:  # runs startup (migrations, seed) like the workflow tests
        yield c


def _reset_ip_limits():
    ui.LOGIN_FAILS.reset("testclient")
    ui.PUBLIC_FORM_LIMIT.reset("testclient")


def _make_user(email, password=STRONG, role="finance"):
    # finance users are never auto-assigned cases, so these accounts do not disturb the workflow tests
    admin = login("admin@wcg.local")
    r = admin.post("/users", data={"email": email, "name": "Sec Test", "role": role, "password": password,
                                   "active": "on"}, follow_redirects=True)
    return admin, r


def test_security_headers_on_both_portals(started):
    for client, path in ((TestClient(app), "/login"), (portal(), "/login")):
        r = client.get(path)
        h = r.headers
        assert "default-src 'self'" in h["content-security-policy"] and "frame-ancestors 'none'" in h[
            "content-security-policy"]
        assert "'unsafe-inline'" not in h["content-security-policy"].split("script-src")[1].split(";")[0]
        assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY"
        assert h["cache-control"] == "no-store" and h["referrer-policy"] == "same-origin"
    assert "no-store" not in TestClient(app).get("/static/app.js").headers.get("cache-control", "")


def test_api_docs_follow_setting(started):
    assert TestClient(app).get("/openapi.json").status_code == (200 if config.API_DOCS_ENABLED else 404)


def test_account_lockout_and_admin_unlock(started):
    _reset_ip_limits()
    admin, r = _make_user("lock.me@wcg.local")
    assert "saved" in r.text
    c = TestClient(app)
    for _ in range(config.LOCKOUT_THRESHOLD):
        c.post("/login", data={"email": "lock.me@wcg.local", "password": "wrong-password-x"})
    # Locked: even the right password is refused, with the same generic message.
    r = c.post("/login", data={"email": "lock.me@wcg.local", "password": STRONG}, follow_redirects=True)
    assert "Invalid email or password." in r.text
    with SessionLocal() as db:
        u = db.query(User).filter_by(email="lock.me@wcg.local").one()
        assert u.locked_until and u.locked_until > utcnow()
        uid = u.id
        assert db.execute(text("select count(*) from audit_log where action='login_locked' and entity_id=:i"),
                          {"i": uid}).scalar() == 1
    # An admin saving the user clears the lock.
    admin.post("/users", data={"id": uid, "email": "lock.me@wcg.local", "name": "Sec Test", "role": "finance",
                               "active": "on"})
    _reset_ip_limits()
    r = c.post("/login", data={"email": "lock.me@wcg.local", "password": STRONG}, follow_redirects=False)
    assert r.status_code == 303 and "/login" not in r.headers["location"]


def test_ip_throttle_on_failed_sign_ins(started):
    _reset_ip_limits()
    c = TestClient(app)
    for i in range(config.IP_FAILED_LOGIN_LIMIT):
        c.post("/login", data={"email": f"nobody{i}@example.com", "password": "x"})
    r = c.post("/login", data={"email": "manager@wcg.local", "password": PW}, follow_redirects=True)
    assert "Too many failed sign-in attempts" in r.text
    _reset_ip_limits()


def test_staff_password_policy(started):
    _, r = _make_user("weak.pw@wcg.local", password="short")
    assert "at least" in r.text
    _, r = _make_user("weak.pw@wcg.local", password="password1234")
    assert "too common" in r.text or "Use at least" in r.text
    _, r = _make_user("weak.pw@wcg.local", password="weak.pw-2026-secure")
    assert "must not contain your email" in r.text


def test_login_redirect_cannot_leave_the_site(started):
    _reset_ip_limits()
    for nxt in ("//evil.example/x", "/\\evil.example", "https://evil.example", "javascript:alert(1)"):
        r = TestClient(app).post("/login", data={"email": "manager@wcg.local", "password": PW, "next": nxt},
                                 follow_redirects=False)
        assert r.headers["location"] == "/", nxt


def test_session_idle_timeout_and_password_change_end_sessions(started, monkeypatch):
    _reset_ip_limits()
    _make_user("session.user@wcg.local")
    user = TestClient(app)
    assert user.post("/login", data={"email": "session.user@wcg.local", "password": STRONG},
                     follow_redirects=False).status_code == 303
    assert user.get("/", follow_redirects=False).status_code == 200
    # Idle past the limit -> signed out.
    real = time.time
    monkeypatch.setattr(hardening.time, "time", lambda: real() + config.SESSION_IDLE_MINUTES * 60 + 5)
    assert user.get("/", follow_redirects=False).status_code == 303
    monkeypatch.setattr(hardening.time, "time", real)
    # Password changed by an admin -> existing sessions end.
    user.post("/login", data={"email": "session.user@wcg.local", "password": STRONG})
    assert user.get("/", follow_redirects=False).status_code == 200
    with SessionLocal() as db:
        uid = db.query(User).filter_by(email="session.user@wcg.local").one().id
    login("admin@wcg.local").post("/users", data={"id": uid, "email": "session.user@wcg.local", "name": "Sec Test",
                                                  "role": "finance", "password": "Another-Strong-Pass-7",
                                                  "active": "on"})
    assert user.get("/", follow_redirects=False).status_code == 303


def test_uploads_only_accept_real_documents_and_download_safely(started):
    cid, _ = new_case("Upload Guard")
    coord = login(case(cid).owner.email)
    act(coord, cid, "upload_document", {"category": "Imaging / radiology"},
        files={"file": ("evil.html", b"<script>alert(1)</script>", "text/html")}, expect_ok=False)
    act(coord, cid, "upload_document", {"category": "Imaging / radiology"},
        files={"file": ("fake.pdf", b"<html><script>alert(1)</script>", "application/pdf")}, expect_ok=False)
    act(coord, cid, "upload_document", {"category": "Imaging / radiology"},
        files={"file": ("scan.png", b"\x89PNG\r\n\x1a\n....", "text/html")})
    with SessionLocal() as db:
        d = db.query(Document).filter_by(case_id=cid).one()
        assert d.content_type == "image/png" and "scan" not in d.stored_name  # browser's claimed type ignored
        did = d.id
    r = coord.get(f"/documents/{did}")
    assert r.status_code == 200 and r.headers["content-disposition"].startswith("attachment")
    assert r.headers["content-security-policy"].startswith("sandbox")


def test_oversized_requests_are_refused(started):
    r = TestClient(app).post("/api/public/enquiries", content=b"x" * 10,
                             headers={"content-length": str(config.MAX_REQUEST_BYTES + 1),
                                      "content-type": "application/json"})
    assert r.status_code == 413


def test_activation_links_expire_and_are_single_use(started):
    cid, _ = new_case("Expiring Link")
    with SessionLocal() as db:
        p = db.get(Patient, case(cid).patient_id)
        token = p.activation_token
        p.activation_expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    assert portal().get(f"/activate/{token}").status_code == 404
    with SessionLocal() as db:
        db.get(Patient, case(cid).patient_id).activation_expires_at = utcnow() + timedelta(hours=1)
        db.commit()
    activate_patient(cid)
    assert portal().get(f"/activate/{token}").status_code == 404  # used once -> dead


def test_public_form_never_shows_an_existing_patients_link(started):
    _reset_ip_limits()
    cid, _ = new_case("Victim Patient", email="victim@example.com")
    token = case(cid).patient.activation_token
    r = TestClient(app).post("/enquire", data={"name": "Attacker", "email": "victim@example.com",
                                               "source_page": "homepage", "treatment": "x", "consent": "on"})
    assert r.status_code == 200 and token not in r.text and "/activate/" not in r.text


def test_intake_key_is_enforced_when_set(started, monkeypatch):
    monkeypatch.setattr(config, "INTAKE_API_KEY", "k" * 32)
    body = {"name": "Keyed", "email": "keyed@example.com", "source_page": "homepage", "consent": True}
    assert TestClient(app).post("/api/public/enquiries", json=body).status_code == 401
    assert TestClient(app).post("/api/public/enquiries", json=body, headers={"X-Intake-Key": "wrong"}).status_code == 401
    assert TestClient(app).post("/api/public/enquiries", json=body,
                                headers={"X-Intake-Key": "k" * 32}).status_code == 201


def test_audit_log_is_append_only(started):
    if engine.dialect.name != "postgresql":
        pytest.skip("trigger is PostgreSQL-only")
    for sql in ("UPDATE audit_log SET detail = 'tampered'", "DELETE FROM audit_log", "TRUNCATE audit_log"):
        with pytest.raises(Exception, match="append-only"):
            with engine.begin() as c:
                c.execute(text(sql))


def test_production_refuses_unsafe_settings(monkeypatch):
    monkeypatch.setattr(config, "PRODUCTION", True)
    with pytest.raises(RuntimeError) as e:
        config.validate_production(patient_secret="")
    msg = str(e.value)
    for needle in ("WCG_SECRET_KEY", "WCG_DEMO_MODE", "WCG_INTAKE_API_KEY", "WCG_COOKIE_SECURE",
                   "WCG_ALLOWED_HOSTS", "WCG_PATIENT_SECRET_KEY", "WCG_PAYMENTS"):
        assert needle in msg
    # A fully configured production setup passes.
    for k, v in {"SECRET_KEY": "s" * 40, "DEMO_MODE": False, "SEED_DEMO": False, "SEED_PASSWORD": "x" * 20,
                 "INTAKE_API_KEY": "i" * 32, "COOKIE_SECURE": True, "ALLOWED_HOSTS": ["admin.example.com"],
                 "PATIENT_PORTAL_URL": "https://patients.example.com",
                 "DATABASE_URL": "postgresql+psycopg://wcg_app:strong@db/wcg", "MIGRATION_DATABASE_URL": "",
                 "PAYMENTS_MODE": "off"}.items():
        monkeypatch.setattr(config, k, v)
    config.validate_production(patient_secret="p" * 40)
