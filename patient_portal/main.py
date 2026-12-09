r"""Patient portal (demo). In production this is part of the WeCureGlobal website; here it lets you test
the patient side of the journey while staff work the case in the admin portal.

It is a separate FastAPI app with its own session cookie, sharing the admin portal's database:
- enquiry-first accounts: the enquiry confirmation carries an activation link where the patient sets a
  password; patients can also register directly and submit their first enquiry later
- case tracking: 8-stage progress, next action, requested documents, options, booking, travel, follow-up
- patient actions: upload records, message the coordinator, choose an option, ask for changes, decline,
  pause or withdraw, request a paid consultation, submit a new enquiry (returning patient)

    .venv\Scripts\python -m uvicorn patient_portal.main:app --port 8001
"""
import os

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import ai_summary, billing, config
from app import patient_actions as pa
from app.csrf import OriginCheckMiddleware
from app.db import get_db
from app.hardening import (
    BodySizeLimitMiddleware, RateLimiter, SecurityHeadersMiddleware, client_ip, is_locked, record_failure,
    record_success, session_fresh, start_session,
)
from app.models import Patient, Payment
from app.security import burn_password_check, hash_password, needs_rehash, verify_password
from app.services import WorkflowError, activation_valid, audit, create_enquiry, send_activation
from app.templating import fmt_dt, money
from app.workflow import DOC_CATEGORIES, LINE_CATEGORIES, PATIENT_STAGES, TRAVEL_ITEMS, patient_stage

HERE = os.path.dirname(os.path.abspath(__file__))
SECRET_KEY = os.getenv("WCG_PATIENT_SECRET_KEY") or (config.SECRET_KEY + "-patient")
config.validate_production(patient_secret=os.getenv("WCG_PATIENT_SECRET_KEY", ""))

app = FastAPI(title="WCG Patient Portal (demo)", docs_url=None, redoc_url=None, openapi_url=None)
# Middleware runs outermost-last: host check -> security headers -> size limit -> cross-site check -> session.
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, same_site="lax", https_only=config.COOKIE_SECURE,
                   session_cookie="__Host-wcg_patient_session" if config.COOKIE_SECURE else "wcg_patient_session",
                   max_age=config.PATIENT_SESSION_MAX_HOURS * 3600)
app.add_middleware(OriginCheckMiddleware, trusted=tuple(config.TRUSTED_ORIGINS), require_source=config.PRODUCTION)
app.add_middleware(BodySizeLimitMiddleware, max_bytes=config.MAX_REQUEST_BYTES)
app.add_middleware(SecurityHeadersMiddleware, hsts=config.COOKIE_SECURE)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)
app.mount("/static", StaticFiles(directory=str(config.BASE_DIR / "app" / "static")), name="static")
app.mount("/pstatic", StaticFiles(directory=os.path.join(HERE, "static")), name="pstatic")

templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))
templates.env.filters["dt"] = fmt_dt
templates.env.filters["money"] = money
templates.env.globals.update(MAX_UPLOAD_MB=config.MAX_UPLOAD_MB,
                             STAGES=PATIENT_STAGES, TRAVEL_ITEMS=TRAVEL_ITEMS, LINE_CATEGORIES=LINE_CATEGORIES,
                             DOC_CATEGORIES=DOC_CATEGORIES, PAY_KINDS=billing.KIND_LABELS,
                             PAYMENTS_ON=billing.enabled, DEMO_PAYMENTS=config.PAYMENTS_MODE == "demo")

# Quotes the patient has been shown (never drafts or quotes still in internal review).
SHARED_QUOTES = ("Shared with Patient", "Accepted", "Declined", "Expired")

CLOSED_TEXT = {
    "completed": "Your treatment journey with WeCureGlobal is complete. Thank you for trusting us.",
    "referral": "We are not able to arrange this treatment through WeCureGlobal. We have sent you a referral "
                "message with suggested next steps.",
    "lost": "This request has been closed because we did not hear back from you. You can start a new "
            "enquiry at any time.",
    "not_proceeding": "This request has been closed as you decided not to proceed. You can start a new "
                      "enquiry at any time.",
    "unreachable": "This request has been closed because we could not reach you. Contact us to reopen it.",
    "hospital_declined": "This request has been closed because no suitable hospital could accept it. "
                         "Your coordinator has been in touch about alternatives.",
    "cancelled": "This request has been cancelled.",
}

# --------------------------------------------------------------- abuse limits (per client IP)
LOGIN_FAILS = RateLimiter(10, 15 * 60)            # wrong passwords, on top of the per-account lockout
BAD_LINKS = RateLimiter(20, 15 * 60)              # invalid or expired activation links
EMAIL_SENDS = RateLimiter(5, 15 * 60)             # registration / reset emails (stops email bombing)


def next_step(case) -> str:
    """Plain-language next action, prioritised by stage (spec section 7)."""
    if case.is_closed:
        return CLOSED_TEXT.get(case.closure_type, "This request is closed.")
    if case.on_hold:
        return "Your request is paused. Message your coordinator whenever you are ready to continue."
    if case.missing_docs:
        return "Please upload the documents we asked for."
    if (billing.enabled() and case.step == 7 and case.selected_quotation_id
            and not any(p.kind == "deposit" for p in case.payments)):
        return "Pay your booking deposit to secure your place - use Pay now below or Payments & billing."
    if any(c.status == "requested" and c.fee and c.payment_status == "pending" for c in case.consultations):
        return "Your consultation is arranged - your coordinator will send the payment details to confirm it."
    return {
        1: "We have received your enquiry. Your coordinator will contact you shortly.",
        2: "Your coordinator will contact you to go through your enquiry. Upload any medical reports you have.",
        3: "Our medical team is reviewing your case.",
        4: "We are asking partner hospitals to review your case and prepare estimates.",
        5: "Your treatment options are being prepared.",
        6: "Your treatment options are ready. Compare them and choose one, or ask us for changes.",
        7: "We are confirming your booking with the hospital and your deposit.",
        8: "Your booking is confirmed. We are preparing your travel - check your travel checklist.",
        9: "You are in treatment. Your local coordinator is with you for anything you need.",
        10: "You have been discharged. We are arranging your return journey and follow-up plan.",
        11: "We will check in with you on your follow-up dates. Contact us any time in between.",
        12: "We will ask for your feedback and send your final invoice.",
    }.get(case.step, "")


def flash(request: Request, text: str, kind: str = "ok") -> None:
    # Assign (not append in place) so the session middleware sees the change and saves it.
    request.session["flashes"] = [*request.session.get("flashes", []), [kind, text]]


def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    flashes = request.session.pop("flashes", [])
    return templates.TemplateResponse(request, name, {"flashes": flashes, "patient": None, **ctx},
                                      status_code=status_code)


def current_patient(request: Request, db: Session) -> Patient | None:
    pid = request.session.get("patient_id")
    p = db.get(Patient, pid) if pid else None
    # Idle / absolute timeouts, and a password change elsewhere ends older sessions.
    if p and not (p.password_hash and session_fresh(request.session, p.password_hash,
                                                    config.PATIENT_SESSION_IDLE_MINUTES,
                                                    config.PATIENT_SESSION_MAX_HOURS)):
        request.session.clear()
        return None
    return p


def sign_in(request: Request, patient: Patient) -> None:
    start_session(request.session, "patient_id", patient.id, patient.password_hash)


def to_login():
    return RedirectResponse("/login", status_code=303)


def back(url: str):
    return RedirectResponse(url, status_code=303)


# --------------------------------------------------------------- account
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request, "login.html")


@app.post("/login")
async def login(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    email = str(form.get("email", "")).strip().lower()[:200]
    password = str(form.get("password", ""))[:256]
    ip = client_ip(request)
    if LOGIN_FAILS.blocked(ip):
        return render(request, "login.html", 429, error="Too many attempts. Please wait a few minutes.", email=email)
    patient = db.scalar(select(Patient).where(func.lower(Patient.email) == email)) if email else None
    locked = is_locked(patient)
    if not patient or not patient.password_hash or locked:
        burn_password_check(password)  # same response time whether or not the account exists
        ok = False
    else:
        ok = verify_password(password, patient.password_hash)
    if not ok:
        LOGIN_FAILS.hit(ip)
        msg = "Email or password is incorrect."
        if patient and not patient.password_hash:
            msg = "Your account is not activated yet. Use the activation link from your confirmation email."
        elif patient and not locked:
            if record_failure(patient):
                audit(db, None, "patient_login_locked", "patient", patient.id, None,
                      "locked after repeated wrong passwords", actor=pa._actor(patient), ip=ip)
            db.commit()
        return render(request, "login.html", 401, error=msg, email=email)
    record_success(patient)
    if needs_rehash(patient.password_hash):
        patient.password_hash = hash_password(password)
    sign_in(request, patient)
    LOGIN_FAILS.reset(ip)
    audit(db, None, "patient_portal_login", "patient", patient.id, None, "signed in", actor=pa._actor(patient), ip=ip)
    db.commit()
    return back("/")


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return to_login()


def _invite(request: Request, db: Session, token: str) -> Patient | None:
    """The patient whose activation / reset link this is, if it is valid and unexpired."""
    ip = client_ip(request)
    if BAD_LINKS.blocked(ip) or not (16 <= len(token) <= 80):
        BAD_LINKS.hit(ip)
        return None
    p = db.scalar(select(Patient).where(Patient.activation_token == token))
    if not activation_valid(p, token):
        BAD_LINKS.hit(ip)
        return None
    return p


@app.get("/activate/{token}", response_class=HTMLResponse)
def activate_page(token: str, request: Request, db: Session = Depends(get_db)):
    p = _invite(request, db, token)
    return render(request, "activate.html", 200 if p else 404, invite=p, token=token if p else "")


@app.post("/activate/{token}")
async def activate(token: str, request: Request, db: Session = Depends(get_db)):
    p = _invite(request, db, token)
    if not p:
        return render(request, "activate.html", 404, invite=None, token="")
    form = await request.form()
    try:
        pa.set_password(db, p, str(form.get("password", "")), str(form.get("confirm", "")), ip=client_ip(request))
    except WorkflowError as e:
        return render(request, "activate.html", 400, invite=p, token=token, error=str(e))
    db.commit()
    sign_in(request, p)
    flash(request, "Your account is ready. Everything you already sent us is here - no need to enter it again.")
    return back("/")


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    return render(request, "register.html")


@app.post("/register")
async def register(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    data = {k: str(form.get(k, "")).strip()[:200] for k in ("name", "email", "phone", "country")}
    ip = client_ip(request)
    if EMAIL_SENDS.blocked(ip):
        return render(request, "register.html", 429, error="Too many requests. Please try again later.", form=data)
    if not data["name"] or "@" not in data["email"]:
        return render(request, "register.html", 400, error="Enter your name and a valid email.", form=data)
    if not form.get("consent"):
        return render(request, "register.html", 400, error="Please accept the privacy notice.", form=data)
    EMAIL_SENDS.hit(ip)
    existing = db.scalar(select(Patient).where(func.lower(Patient.email) == data["email"].lower()))
    demo_link = None
    if existing:
        # Never create a duplicate profile: re-send the link for the existing one.
        send_activation(db, existing, None, reset=bool(existing.password_hash))
    else:
        p = Patient(name=data["name"], email=data["email"], phone=data["phone"], country=data["country"],
                    registered_directly=True)
        db.add(p)
        db.flush()
        p.ref = f"P-{p.id:06d}"
        audit(db, None, "patient_created", "patient", p.id, None, f"{p.ref} registered directly (no enquiry yet)",
              actor=f"{p.name} (patient portal)")
        demo_link = send_activation(db, p)
    db.commit()
    return render(request, "registered.html", email=data["email"], demo_link=demo_link if config.DEMO_MODE else None)


@app.get("/forgot", response_class=HTMLResponse)
def forgot_page(request: Request):
    return render(request, "forgot.html")


@app.post("/forgot")
async def forgot(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    email = str(form.get("email", "")).strip().lower()[:200]
    ip = client_ip(request)
    if EMAIL_SENDS.blocked(ip):
        return render(request, "forgot.html", 429, error="Too many requests. Please try again later.")
    EMAIL_SENDS.hit(ip)
    p = db.scalar(select(Patient).where(func.lower(Patient.email) == email)) if email else None
    if p:
        send_activation(db, p, None, reset=bool(p.password_hash))
        db.commit()
    # Same answer either way, so the form does not reveal who has an account.
    return render(request, "forgot.html", sent=True)


@app.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    return render(request, "profile.html", patient=patient)


@app.post("/profile")
async def profile(request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    pa.update_profile(db, patient, dict(await request.form()))
    db.commit()
    flash(request, "Profile saved.")
    return back("/profile")


# --------------------------------------------------------------- requests
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    incomplete = [label for field, label in (("phone", "phone"), ("country", "country"), ("dob", "date of birth"))
                  if not getattr(patient, field)]
    return render(request, "dashboard.html", patient=patient, cases=patient.cases, stage=patient_stage,
                  next_step=next_step, incomplete=incomplete)


@app.get("/enquiries/new", response_class=HTMLResponse)
def new_enquiry_page(request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    return render(request, "enquiry_new.html", patient=patient)


@app.post("/enquiries/new")
async def new_enquiry(request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    form = await request.form()
    data = {k: str(form.get(k, "")).strip() for k in ("treatment", "destination", "hospital_pref", "message")}
    if not data["treatment"]:
        return render(request, "enquiry_new.html", 400, patient=patient, error="Tell us which treatment or service "
                      "you are looking for.", form=data)
    if not form.get("consent"):
        return render(request, "enquiry_new.html", 400, patient=patient, error="Please accept the privacy notice.",
                      form=data)
    try:
        _, case, _ = create_enquiry(db, {
            **data, "name": patient.name, "email": patient.email, "phone": patient.phone,
            "country": patient.country, "consent": True, "channel": "patient_portal",
            "source_page": "returning" if patient.cases else "homepage",
        })
    except WorkflowError as e:
        db.rollback()
        return render(request, "enquiry_new.html", 400, patient=patient, error=str(e), form=data)
    db.commit()
    ai_summary.queue(case.id)
    flash(request, f"Thank you - your new request {case.ref} has been received. Your coordinator will contact you.")
    return back(f"/cases/{case.ref}")


@app.get("/cases/{ref}", response_class=HTMLResponse)
def case_page(ref: str, request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    case = pa.patient_case(db, patient, ref)
    if not case:  # never reveal whether someone else's case exists
        return render(request, "notfound.html", 404, patient=patient)
    audit(db, None, "patient_portal_view", "case", case.id, case.id, f"viewed {case.ref}", actor=pa._actor(patient))
    db.commit()
    quotes = [q for q in case.quotations if q.status in SHARED_QUOTES]
    return render(
        request, "case.html", patient=patient, case=case, enquiry=case.enquiries[0] if case.enquiries else None,
        stage=patient_stage(case), next_text=next_step(case), quotes=quotes,
        messages=[m for m in case.messages if m.visible_to_patient],
        my_docs=[d for d in case.documents if d.uploaded_by_patient],
        deposit_paid=any(p.kind == "deposit" and p.verified for p in case.payments),
        can_decide=case.step == 6 and not case.on_hold and not case.is_closed,
        dues=billing.dues_for_case(db, case) if billing.enabled() else [],
    )


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# Each action returns the confirmation shown to the patient.
ACTIONS = {
    "message": lambda db, p, c, f: (pa.send_message(db, p, c, f.get("body")),
                                    "Message sent to your coordinator."),
    "choose": lambda db, p, c, f: (pa.choose_option(db, p, c, _int(f.get("quotation_id"))),
                                   "Thank you - your choice has been sent. We will confirm your booking."),
    "changes": lambda db, p, c, f: (pa.request_changes(db, p, c, f.get("notes")),
                                    "Your request for changes has been sent. We will prepare revised options."),
    "decline": lambda db, p, c, f: (pa.decline_all(db, p, c, f.get("reason")), "Your request has been closed."),
    "pause": lambda db, p, c, f: (pa.pause(db, p, c, f.get("reason")), "Your request is paused."),
    "resume": lambda db, p, c, f: (pa.request_resume(db, p, c),
                                   "We have told your coordinator you want to continue."),
    "withdraw": lambda db, p, c, f: (pa.withdraw(db, p, c, f.get("reason")), "Your request has been closed."),
    "consultation": lambda db, p, c, f: (
        pa.request_consultation(db, p, c, f.get("specialty"), f.get("preferred"), f.get("details")),
        "Consultation request sent. Your coordinator will confirm the doctor, fee and time."),
}


@app.post("/cases/{ref}/upload")
async def upload(ref: str, request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    case = pa.patient_case(db, patient, ref)
    if not case:
        return render(request, "notfound.html", 404, patient=patient)
    form = await request.form()
    up = form.get("file")
    try:
        if not up or not getattr(up, "filename", ""):
            raise WorkflowError("Choose a file to upload.")
        content = await up.read()
        pa.upload(db, patient, case, str(form.get("category", "")), up.filename, content, up.content_type or "")
        db.commit()
        flash(request, "Uploaded - thank you. Your coordinator will check it.")
    except WorkflowError as e:
        db.rollback()
        flash(request, str(e), "err")
    return back(f"/cases/{ref}#documents")


@app.post("/cases/{ref}/{action}")
async def case_action(ref: str, action: str, request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    case = pa.patient_case(db, patient, ref)
    if not case or action not in ACTIONS:
        return render(request, "notfound.html", 404, patient=patient)
    form = await request.form()
    f = {k: str(v) for k, v in form.items()}
    try:
        _, msg = ACTIONS[action](db, patient, case, f)
        db.commit()
    except WorkflowError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/cases/{ref}")
    if action == "choose" and billing.enabled():
        deposit = next((d for d in billing.dues_for_case(db, case) if d.kind == "deposit"), None)
        if deposit:  # straight on to paying the deposit that secures the booking
            flash(request, "Thank you - your choice has been sent. Pay your booking deposit now to secure it.")
            return back(f"/pay/{deposit.key}")
    flash(request, msg)
    return back(f"/cases/{ref}")


# --------------------------------------------------------------- payments & billing
@app.get("/billing", response_class=HTMLResponse)
def billing_page(request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    payments = billing.history(patient)
    invoices = sorted((i for c in patient.cases for i in c.invoices), key=lambda i: i.created_at, reverse=True)
    paid = {}
    for p in payments:
        if p.kind != "refund":
            paid[p.currency] = paid.get(p.currency, 0) + p.amount
    dues = billing.dues_for_patient(db, patient) if billing.enabled() else []
    owed = {}
    for d in dues:
        owed[d.currency] = owed.get(d.currency, 0) + d.amount
    return render(request, "billing.html", patient=patient, dues=dues, payments=payments, invoices=invoices,
                  paid=paid, owed=owed)


@app.get("/pay/{key}", response_class=HTMLResponse)
def checkout_page(key: str, request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    due = billing.find_due(db, patient, key) if billing.enabled() else None
    if not due:
        flash(request, "This payment is not due any more. It may already be paid.", "err")
        return back("/billing")
    return render(request, "checkout.html", patient=patient, due=due)


@app.post("/pay/{key}")
def checkout(key: str, request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    try:
        p = billing.pay(db, patient, key, ip=client_ip(request))
        db.commit()
    except WorkflowError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back("/billing")
    return back(f"/billing/receipts/{p.id}")


@app.get("/billing/receipts/{payment_id}", response_class=HTMLResponse)
def receipt(payment_id: int, request: Request, db: Session = Depends(get_db)):
    patient = current_patient(request, db)
    if not patient:
        return to_login()
    p = db.get(Payment, payment_id)
    if not p or p.case.patient_id != patient.id:
        return render(request, "notfound.html", 404, patient=patient)
    return render(request, "receipt.html", patient=patient, p=p)


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True}
