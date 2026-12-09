"""Demo data: one user per role, partner hospitals, and cases at different steps of the flow.
All demo cases are driven through the real workflow actions, so their history is consistent."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .actions import Form, perform
from .models import Case, Hospital, User
from .security import hash_password
from .services import create_enquiry, save_document

USERS = [
    ("admin@wcg.local", "Aisha Admin", "admin"),
    ("manager@wcg.local", "Rahul Verma", "manager"),
    ("coord1@wcg.local", "Priya Sharma", "coordinator"),
    ("coord2@wcg.local", "Daniel Okafor", "coordinator"),
    ("doctor@wcg.local", "Dr. Meera Iyer", "physician"),
    ("finance@wcg.local", "Hannah Lee", "finance"),
    ("local@wcg.local", "Kemal Arslan", "local_coordinator"),
]

HOSPITALS = [
    ("Apollo Hospitals", "Chennai", "India", "Cardiology, Orthopaedics, Oncology, Transplant", "JCI", 3),
    ("Medanta The Medicity", "Gurugram", "India", "Cardiology, Neurology, Oncology, Transplant", "JCI", 3),
    ("Acibadem Maslak", "Istanbul", "Turkey", "Oncology, Orthopaedics, Cosmetic, Fertility", "JCI", 4),
    ("Bumrungrad International", "Bangkok", "Thailand", "Cardiology, Orthopaedics, Ophthalmology", "JCI", 3),
    ("Memorial Sisli", "Istanbul", "Turkey", "Cardiology, Transplant, Fertility", "JCI", 5),
]


def partner_email(hospital: Hospital) -> str:
    return f"partner@{hospital.name.split()[0].lower()}.example"


def seed(db: Session) -> None:
    if db.scalar(select(User).limit(1)):
        return
    pw = hash_password(config.SEED_PASSWORD)
    for email, name, role in USERS:
        db.add(User(email=email, name=name, role=role, password_hash=pw))
    hospitals = []
    for name, city, country, specs, acc, sla in HOSPITALS:
        h = Hospital(name=name, city=city, country=country, specialties=specs, accreditation=acc,
                     review_sla_days=sla, contact_email=f"intl@{name.split()[0].lower()}.example")
        db.add(h)
        hospitals.append(h)
    db.flush()
    for h in hospitals:  # one partner login per hospital, e.g. partner@apollo.example
        db.add(User(email=partner_email(h), name=f"{h.name} International Desk", role="hospital",
                    password_hash=pw, hospital_id=h.id))
    db.commit()
    if config.SEED_DEMO:
        _demo_cases(db, hospitals)


def _u(db, email) -> User:
    return db.scalar(select(User).where(User.email == email))


def _act(db, user, case, name, **data):
    lists = {k: v for k, v in data.items() if isinstance(v, list)}
    perform(db, user, case, name, Form(data, lists))


def _doc(db, case, user, category="Medical history / diagnosis", name="report.pdf"):
    save_document(db, case, category, name, b"%PDF-1.4 demo document", "application/pdf", user)
    db.commit()


def _to_review(db, case: Case, specialty: str, country: str):
    coord = case.owner
    _act(db, coord, case, "triage_update", specialty=specialty, country=country,
         consent_confirmed="on", contacted="on")
    _doc(db, case, coord)
    _act(db, coord, case, "send_to_review")


def _quotes(db, case: Case, hospitals):
    coord, doctor, finance = case.owner, _u(db, "doctor@wcg.local"), _u(db, "finance@wcg.local")
    _act(db, doctor, case, "clinical_review", decision="approve", notes="Suitable for treatment abroad.")
    _act(db, coord, case, "submit_to_hospitals", hospital_ids=[str(hospitals[0].id), str(hospitals[1].id)])
    for i, sub in enumerate(case.submissions):
        _act(db, coord, case, "hospital_response", submission_id=str(sub.id), status="review_completed",
             notes="Reviewed, can treat.")
        _act(db, coord, case, "save_quotation", hospital_id=str(sub.hospital_id), currency="USD",
             valid_until="2027-01-31", inclusions="Surgery, 5 nights ward stay, medicines",
             exclusions="Flights, visa fees",
             line_desc=["Procedure package", "Pre-op investigations", "WCG coordination fee", "Hotel (7 nights)"],
             line_cat=["hospital", "hospital", "wcg_fee", "third_party"],
             line_type=["confirmed", "indicative", "confirmed", "indicative"],
             line_amount=[str(6500 + i * 900), "450", "600", "560"])
    _act(db, coord, case, "submit_for_qc")
    return coord, finance


def _demo_cases(db: Session, hospitals) -> None:
    people = [
        dict(name="Fatima Al-Sayed", email="fatima@example.com", phone="+971 50 123 4567", country="UAE",
             source_page="treatment", treatment="Knee replacement", destination="India",
             message="Both knees painful for 3 years, doctor recommends replacement.", consent="on"),
        dict(name="John Mensah", email="john.mensah@example.com", phone="+233 24 555 0101", country="Ghana",
             source_page="cost_estimator", treatment="Coronary bypass (CABG)", destination="India",
             message="Need cost estimate for bypass surgery.", consent="on"),
        dict(name="Olga Petrova", email="olga@example.com", phone="+7 912 000 1122", country="Russia",
             source_page="hospital", treatment="Breast cancer treatment", destination="Turkey",
             hospital_pref="Acibadem Maslak", message="Diagnosed last month, looking for options.", consent="on"),
        dict(name="Samuel Kariuki", email="samuel.k@example.com", phone="+254 700 111 222", country="Kenya",
             source_page="homepage", treatment="Hip replacement", destination="India",
             message="Hip pain after an accident.", consent="on"),
        dict(name="Leila Haddad", email="leila@example.com", phone="+961 3 444 555", country="Lebanon",
             source_page="doctor", treatment="IVF", destination="Turkey", message="Second opinion first.", consent="on"),
        dict(name="Ahmed Noor", email="ahmed.noor@example.com", phone="+252 61 777 8888", country="Somalia",
             source_page="destination", treatment="Cataract surgery", destination="Thailand", message="", consent=""),
    ]
    cases = []
    for p in people:
        _, case, _ = create_enquiry(db, p)
        db.commit()
        cases.append(case)

    # Case 0: at step 3 (clinical review)
    _to_review(db, cases[0], "Orthopaedics", "India")
    # Case 1: at step 6 (options shared, awaiting decision)
    _to_review(db, cases[1], "Cardiology", "India")
    coord, finance = _quotes(db, cases[1], hospitals)
    for q in cases[1].quotations:
        _act(db, finance, cases[1], "qc_quote", quotation_id=str(q.id), decision="approve")
    _act(db, finance, cases[1], "publish_options")
    # Case 3: in treatment (step 9)
    c = cases[3]
    _to_review(db, c, "Orthopaedics", "India")
    coord, finance = _quotes(db, c, hospitals)
    for q in c.quotations:
        _act(db, finance, c, "qc_quote", quotation_id=str(q.id), decision="approve")
    _act(db, finance, c, "publish_options")
    _act(db, coord, c, "patient_accepts", quotation_id=str(c.quotations[0].id))
    _act(db, finance, c, "confirm_hospital", confirmation_ref="APOLLO/ADM/2026/7781")
    _act(db, finance, c, "record_payment", kind="deposit", amount="2000", reference="TT-889201", verified="on")
    _act(db, finance, c, "confirm_booking")
    local = _u(db, "local@wcg.local")
    _act(db, coord, c, "update_travel", item_invitation_letter="done", item_visa="done", item_flights="done",
         item_stay="done", item_pickup="done", item_admission="done", item_interpreter="na",
         item_caregiver="na", item_accessibility="na", arrival_date="2026-11-18",
         local_coordinator_id=str(local.id))
    _act(db, coord, c, "start_treatment")
    _act(db, local, c, "treatment_update", kind="daily", text="Admitted, pre-op tests done. Surgery scheduled tomorrow.")
    # Case 4: at step 2 with records requested
    _act(db, cases[4].owner, cases[4], "request_records",
         categories=["Blood / laboratory investigations", "Previous treatment records"])
    db.commit()
