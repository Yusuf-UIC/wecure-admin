"""Website integration: duplicate-safe intake (external_ref) and medical records sent with a website
enquiry. Shares the test database and helpers with test_workflow (importing it prepares the database)."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from test_workflow import new_case  # noqa: F401  (import prepares the test database)

from app import config
from app.db import SessionLocal
from app.main import app
from app.models import Document, Enquiry
from app.routers import api

PDF = b"%PDF-1.4\n% website upload test\n"


@pytest.fixture(scope="module")
def started():
    with TestClient(app) as c:  # runs startup (migrations, seed) like the workflow tests
        yield c


@pytest.fixture(autouse=True)
def _reset_limits():
    api.INTAKE_LIMIT.reset("testclient")
    api.DOCS_LIMIT.reset("testclient")


def _body(ref, **extra):
    body = {"name": "Web Patient", "email": f"{ref.lower()}@example.com", "country": "IN",
            "source_page": "treatment", "treatment": "Knee replacement", "consent": True, "external_ref": ref}
    body.update(extra)
    return body


def _upload(ref, name="scan.pdf", content=PDF, category="Imaging / radiology", headers=None):
    return TestClient(app).post(f"/api/public/enquiries/{ref}/documents", headers=headers or {},
                                files={"file": (name, content, "application/pdf")}, data={"category": category})


def test_same_external_ref_returns_the_first_case(started):
    c = TestClient(app)
    first = c.post("/api/public/enquiries", json=_body("WCG-TEST-0001"))
    assert first.status_code == 201, first.text
    assert first.json()["duplicate"] is False
    again = c.post("/api/public/enquiries", json=_body("WCG-TEST-0001"))
    assert again.status_code == 200
    assert again.json()["duplicate"] is True
    assert again.json()["case_ref"] == first.json()["case_ref"]
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Enquiry)
                         .where(Enquiry.external_ref == "WCG-TEST-0001")) == 1


def test_enquiries_without_external_ref_still_create_a_case_each(started):
    c = TestClient(app)
    body = {"name": "Plain Patient", "email": "plain@example.com", "source_page": "homepage", "consent": True}
    a = c.post("/api/public/enquiries", json=body)
    b = c.post("/api/public/enquiries", json=body)
    assert a.status_code == b.status_code == 201
    assert a.json()["case_ref"] != b.json()["case_ref"]


def test_website_document_is_attached_once(started):
    case_ref = TestClient(app).post("/api/public/enquiries", json=_body("WCG-TEST-0002")).json()["case_ref"]
    r = _upload("WCG-TEST-0002")
    assert r.status_code == 201, r.text
    assert r.json()["case_ref"] == case_ref and r.json()["duplicate"] is False
    again = _upload("WCG-TEST-0002")
    assert again.status_code == 200 and again.json()["duplicate"] is True
    assert again.json()["document_id"] == r.json()["document_id"]
    with SessionLocal() as db:
        doc = db.get(Document, r.json()["document_id"])
        assert doc.uploaded_by_patient and doc.review_status == "pending"
        assert doc.category == "Imaging / radiology"
        assert db.scalar(select(func.count()).select_from(Document).where(Document.case_id == doc.case_id)) == 1


def test_unknown_category_falls_back_to_other(started):
    TestClient(app).post("/api/public/enquiries", json=_body("WCG-TEST-0003"))
    r = _upload("WCG-TEST-0003", name="report.pdf", category="medical_report")
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        assert db.get(Document, r.json()["document_id"]).category == "Other supporting document"


def test_document_for_unknown_enquiry_is_404(started):
    assert _upload("WCG-DOES-NOT-EXIST").status_code == 404


def test_document_content_is_checked(started):
    TestClient(app).post("/api/public/enquiries", json=_body("WCG-TEST-0004"))
    assert _upload("WCG-TEST-0004", name="fake.pdf", content=b"this is not a pdf").status_code == 422


def test_oversized_document_is_413(started, monkeypatch):
    TestClient(app).post("/api/public/enquiries", json=_body("WCG-TEST-0005"))
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 10)
    assert _upload("WCG-TEST-0005").status_code == 413


def test_upload_limit_matches_the_website_and_is_reported(started, monkeypatch):
    assert config.MAX_UPLOAD_MB == 50  # the website form and backend allow 50 MB per file
    TestClient(app).post("/api/public/enquiries", json=_body("WCG-TEST-0007"))
    monkeypatch.setattr(config, "MAX_UPLOAD_MB", 1)
    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 1024 * 1024)
    r = _upload("WCG-TEST-0007", content=PDF + b"0" * (2 * 1024 * 1024))
    assert r.status_code == 413 and "1 MB" in r.json()["detail"]


def test_hospital_preference_from_the_website_is_kept(started):
    r = TestClient(app).post("/api/public/enquiries", json=_body("WCG-TEST-0008", source_page="hospital",
                                                                 hospital_pref="Apollo Hospitals Chennai"))
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        enq = db.scalar(select(Enquiry).where(Enquiry.external_ref == "WCG-TEST-0008"))
        assert enq.hospital_pref == "Apollo Hospitals Chennai" and enq.source_page == "hospital"


def test_document_endpoint_requires_the_intake_key(started, monkeypatch):
    TestClient(app).post("/api/public/enquiries", json=_body("WCG-TEST-0006"))
    monkeypatch.setattr(config, "INTAKE_API_KEY", "k" * 32)
    assert _upload("WCG-TEST-0006").status_code == 401
    assert _upload("WCG-TEST-0006", headers={"X-Intake-Key": "wrong"}).status_code == 401
    assert _upload("WCG-TEST-0006", headers={"X-Intake-Key": "k" * 32}).status_code == 201
