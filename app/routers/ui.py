import json
import re
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import config
from ..actions import Form, allowed_actions, perform
from .. import ai_summary
from ..db import SessionLocal, get_db
from ..realtime import hub
from ..hardening import (
    RateLimiter, client_ip, is_locked, password_problem, password_stamp, record_failure, record_success,
    safe_redirect, start_session,
)
from ..models import (
    AuditLog, Case, Document, Enquiry, FollowUp, Hospital, HospitalSubmission, Invoice, Patient, Payment,
    Quotation, StaffNotification, Task, User, utcnow,
)
from ..security import (
    Forbidden, burn_password_check, current_user, hash_password, needs_rehash, require_roles, verify_password,
)
from ..services import (
    DEFAULT_SETTINGS, WorkflowError, activation_link, audit, create_enquiry, get_setting, run_escalations,
    send_activation, set_setting, step_sla_hours, users_with_role,
)
from ..templating import templates
from ..workflow import (
    CLOSED_STEP, ENTRY_POINTS, PATIENT_STAGES, ROLES, STAFF_ROLES, STEPS, can_act_now, can_see, can_view_case,
    patient_stage, visible_cases_stmt,
)

router = APIRouter(include_in_schema=False)


# ---------------------------------------------------------------- helpers
def flash(request: Request, text: str, kind: str = "ok") -> None:
    # Assign (not append in place) so the session middleware sees the change and saves it.
    request.session["flash"] = [*request.session.get("flash", []), [kind, text]]


def render(request: Request, name: str, user: User | None, db: Session | None = None, **ctx):
    unread = 0
    if user and db is not None:
        unread = db.scalar(select(func.count(StaffNotification.id)).where(
            StaffNotification.user_id == user.id, StaffNotification.read.is_(False))) or 0
    flashes = request.session.pop("flash", [])
    return templates.TemplateResponse(request, name, {
        "user": user, "unread": unread, "flashes": flashes, "path": request.url.path,
        "patient_stage": patient_stage, "can_see": can_see, **ctx,
    })


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


async def read_form(request: Request) -> Form:
    form = await request.form()
    data, lists, files = {}, {}, {}
    for key in set(form.keys()):
        values = form.getlist(key)
        if values and hasattr(values[0], "filename"):
            up = values[0]
            if up.filename:
                files[key] = (up.filename, await up.read(), up.content_type)
            continue
        data[key] = values[-1] if values else ""
        lists[key] = values
    return Form(data, lists, files)


def get_case_or_403(db: Session, user: User, case_id: int) -> Case:
    case = db.get(Case, case_id)
    if not case:
        raise Forbidden("Case not found.")
    if user.role == "hospital" or not can_view_case(user, case):
        raise Forbidden("You do not have access to this case.")
    return case


def is_overdue(case: Case) -> bool:
    return bool(case.sla_due_at and case.sla_due_at < utcnow() and not case.is_closed and not case.on_hold)


# ---------------------------------------------------------------- auth
@router.get("/login")
def login_page(request: Request, next: str = "/"):
    return render(request, "login.html", None, next=next)


# Failed sign-ins per client IP (15 minute window), on top of the per-account lockout.
LOGIN_FAILS = RateLimiter(config.IP_FAILED_LOGIN_LIMIT, 15 * 60)
# Public test enquiry form: submissions per client IP per minute.
PUBLIC_FORM_LIMIT = RateLimiter(config.PUBLIC_RATE_PER_MINUTE, 60)


@router.post("/login")
async def login(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    email = str(form.get("email", "")).strip().lower()[:200]
    password = str(form.get("password", ""))[:256]
    nxt = safe_redirect(str(form.get("next") or "/"))
    ip = client_ip(request)
    retry = back(f"/login?next={quote(nxt)}")
    if LOGIN_FAILS.blocked(ip):
        audit(db, None, "login_throttled", "user", None, None, email, ip=ip)
        db.commit()
        flash(request, "Too many failed sign-in attempts. Please wait a few minutes and try again.", "err")
        return retry
    user = db.scalar(select(User).where(func.lower(User.email) == email)) if email else None
    if not user or is_locked(user):
        burn_password_check(password)  # same response time and message whether or not the account exists
        ok = False
    else:
        ok = verify_password(password, user.password_hash) and user.active
    if not ok:
        LOGIN_FAILS.hit(ip)
        locked_now = bool(user and user.active and not is_locked(user) and record_failure(user))
        action = "login_locked" if locked_now else "login_failed"
        detail = email + (" - account locked after repeated failures" if locked_now else
                          " - account is locked" if is_locked(user) else "")
        audit(db, None, action, "user", user.id if user else None, None, detail, ip=ip)
        db.commit()
        flash(request, "Invalid email or password.", "err")
        return retry
    record_success(user)
    if needs_rehash(user.password_hash):  # upgrade older hashes to the current cost
        user.password_hash = hash_password(password)
    user.last_login_at = utcnow()
    start_session(request.session, "uid", user.id, user.password_hash)
    LOGIN_FAILS.reset(ip)
    audit(db, user, "login", "user", user.id, ip=ip)
    db.commit()
    return back("/hospital-portal" if user.role == "hospital" else nxt)


@router.get("/logout")
def logout(request: Request):
    uid = request.session.get("uid")
    request.session.clear()
    if uid:
        with SessionLocal() as db:
            audit(db, db.get(User, uid), "logout", "user", uid, ip=client_ip(request))
            db.commit()
    return back("/login")


# ---------------------------------------------------------------- dashboard
@router.get("/")
def dashboard(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    if user.role == "hospital":
        return back("/hospital-portal")
    run_escalations(db)
    cases = list(db.scalars(visible_cases_stmt(user)))
    open_cases = [c for c in cases if not c.is_closed]
    pipeline = Counter(patient_stage(c) for c in open_cases)
    steps = Counter(c.step for c in open_cases)
    my_queue = [c for c in open_cases if can_act_now(user, c)]
    my_queue.sort(key=lambda c: (c.sla_due_at or datetime.max))
    overdue = [c for c in open_cases if is_overdue(c)]
    on_hold = [c for c in open_cases if c.on_hold]
    ctx = dict(pipeline=pipeline, steps=steps, my_queue=my_queue[:12], overdue=overdue, on_hold=on_hold,
               open_count=len(open_cases), closed_count=len(cases) - len(open_cases))
    if user.role in ("admin", "manager"):
        ctx["workload"] = [
            (c, sum(1 for x in open_cases if x.owner_id == c.id),
             sum(1 for x in open_cases if x.owner_id == c.id and is_overdue(x)))
            for c in users_with_role(db, "coordinator")
        ]
        ctx["recent"] = list(db.scalars(select(AuditLog).where(AuditLog.case_id.is_not(None))
                                        .order_by(AuditLog.id.desc()).limit(10)))
        ctx["sources"] = Counter(e.source_page for e in db.scalars(select(Enquiry)))
        ctx["outcomes"] = Counter(c.closure_type for c in cases if c.is_closed)
    my_tasks = list(db.scalars(select(Task).where(Task.assignee_id == user.id, Task.status == "open")
                               .order_by(Task.due_at.is_(None), Task.due_at).limit(8)))
    return render(request, "dashboard.html", user, db, my_tasks=my_tasks, **ctx)


# ---------------------------------------------------------------- enquiries
ENQ_ROLES = ("admin", "manager", "coordinator")


@router.get("/enquiries")
def enquiries(request: Request, q: str = "", source: str = "", db: Session = Depends(get_db),
              user: User = Depends(require_roles(*ENQ_ROLES))):
    stmt = select(Enquiry).join(Patient).order_by(Enquiry.id.desc())
    if user.role == "coordinator":
        stmt = stmt.join(Case, Enquiry.case_id == Case.id).where(Case.owner_id == user.id)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Patient.name.ilike(like), Enquiry.ref.ilike(like), Patient.email.ilike(like),
                              Enquiry.treatment.ilike(like)))
    if source:
        stmt = stmt.where(Enquiry.source_page == source)
    rows = list(db.scalars(stmt.limit(300)))
    return render(request, "enquiries.html", user, db, rows=rows, q=q, source=source, sources=ENTRY_POINTS)


@router.get("/enquiries/new")
def enquiry_new(request: Request, patient_id: int | None = None, db: Session = Depends(get_db),
                user: User = Depends(require_roles(*ENQ_ROLES))):
    patient = db.get(Patient, patient_id) if patient_id else None
    return render(request, "enquiry_new.html", user, db, sources=ENTRY_POINTS, patient=patient,
                  hospitals=list(db.scalars(select(Hospital).where(Hospital.active.is_(True)))))


@router.post("/enquiries/new")
async def enquiry_create(request: Request, db: Session = Depends(get_db),
                         user: User = Depends(require_roles(*ENQ_ROLES))):
    form = await request.form()
    data = {k: str(v) for k, v in form.items()}
    try:
        enq, case, returning = create_enquiry(db, data, user)
        db.commit()
        ai_summary.queue(case.id)
    except WorkflowError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back("/enquiries/new")
    flash(request, f"{enq.ref} created as case {case.ref}" + (" (existing patient linked)" if returning else ""))
    if can_view_case(user, case):
        return back(f"/cases/{case.id}")
    return back("/enquiries")


# ---------------------------------------------------------------- patients
@router.get("/patients")
def patients(request: Request, q: str = "", db: Session = Depends(get_db),
             user: User = Depends(require_roles(*ENQ_ROLES))):
    stmt = select(Patient).order_by(Patient.id.desc())
    if user.role == "coordinator":
        stmt = stmt.where(Patient.id.in_(select(Case.patient_id).where(Case.owner_id == user.id)))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Patient.name.ilike(like), Patient.ref.ilike(like), Patient.email.ilike(like),
                              Patient.phone.ilike(like), Patient.country.ilike(like)))
    return render(request, "patients.html", user, db, rows=list(db.scalars(stmt.limit(300))), q=q)


@router.get("/patients/{pid}")
def patient_detail(pid: int, request: Request, db: Session = Depends(get_db),
                   user: User = Depends(require_roles(*ENQ_ROLES))):
    p = db.get(Patient, pid)
    if not p:
        raise Forbidden("Patient not found.")
    if user.role == "coordinator" and not any(c.owner_id == user.id for c in p.cases):
        raise Forbidden("You do not have access to this patient.")
    audit(db, user, "patient_viewed", "patient", p.id)
    link = activation_link(p)
    db.commit()
    return render(request, "patient_detail.html", user, db, p=p, activation_url=link if config.DEMO_MODE else None)


@router.post("/patients/{pid}/activation")
def patient_send_activation(pid: int, request: Request, db: Session = Depends(get_db),
                            user: User = Depends(require_roles(*ENQ_ROLES))):
    p = db.get(Patient, pid)
    if not p or (user.role == "coordinator" and not any(c.owner_id == user.id for c in p.cases)):
        raise Forbidden("You do not have access to this patient.")
    send_activation(db, p, user, reset=bool(p.password_hash))
    db.commit()
    flash(request, "A new patient portal link was sent to the patient (recorded in the communication log).")
    return back(f"/patients/{pid}")


@router.post("/patients/{pid}")
async def patient_update(pid: int, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(require_roles(*ENQ_ROLES))):
    p = db.get(Patient, pid)
    if not p or (user.role == "coordinator" and not any(c.owner_id == user.id for c in p.cases)):
        raise Forbidden("You do not have access to this patient.")
    form = await request.form()
    changes = []
    for field in ("name", "email", "phone", "country", "dob", "gender"):
        v = str(form.get(field, "")).strip()
        if field == "name" and not v:
            continue
        if v != getattr(p, field):
            changes.append(field)
            setattr(p, field, v)
    audit(db, user, "patient_updated", "patient", p.id, None, ", ".join(changes) or "no changes")
    db.commit()
    flash(request, "Patient profile saved.")
    return back(f"/patients/{pid}")


# ---------------------------------------------------------------- activation (patient account, enquiry-first)
@router.get("/activate/{token}")
def activate(token: str, request: Request, db: Session = Depends(get_db)):
    token = re.sub(r"[^A-Za-z0-9_-]", "", token)[:80]
    return RedirectResponse(f"{config.PATIENT_PORTAL_URL}/activate/{token}", status_code=303)


# ---------------------------------------------------------------- cases
@router.get("/cases")
def cases(request: Request, q: str = "", stage: str = "", view: str = "open", owner: str = "",
          db: Session = Depends(get_db), user: User = Depends(require_roles(*STAFF_ROLES))):
    stmt = visible_cases_stmt(user).join(Patient).order_by(Case.id.desc())
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Case.ref.ilike(like), Patient.name.ilike(like), Case.treatment.ilike(like),
                              Case.country.ilike(like), Case.specialty.ilike(like)))
    if owner.isdigit():
        stmt = stmt.where(Case.owner_id == int(owner))
    rows = list(db.scalars(stmt.limit(500)))
    if view == "open":
        rows = [c for c in rows if not c.is_closed]
    elif view == "closed":
        rows = [c for c in rows if c.is_closed]
    elif view == "overdue":
        rows = [c for c in rows if is_overdue(c)]
    elif view == "hold":
        rows = [c for c in rows if c.on_hold and not c.is_closed]
    elif view == "mine":
        rows = [c for c in rows if can_act_now(user, c)]
    if stage:
        rows = [c for c in rows if patient_stage(c) == stage]
    return render(request, "cases.html", user, db, rows=rows, q=q, stage=stage, view=view, owner=owner,
                  coordinators=users_with_role(db, "coordinator"), is_overdue=is_overdue)


@router.get("/cases/{case_id}")
def case_detail(case_id: int, request: Request, db: Session = Depends(get_db),
                user: User = Depends(require_roles(*STAFF_ROLES))):
    case = get_case_or_403(db, user, case_id)
    audit(db, user, "case_viewed", "case", case.id, case.id)
    db.commit()
    hospitals = list(db.scalars(select(Hospital).where(Hospital.active.is_(True)).order_by(Hospital.name)))
    timeline = list(db.scalars(select(AuditLog).where(AuditLog.case_id == case.id).order_by(AuditLog.id.desc())))
    if not can_see(user, "audit"):
        timeline = [t for t in timeline if t.action not in ("case_viewed", "document_downloaded")]
    return render(
        request, "case_detail.html", user, db, case=case, acts=allowed_actions(user, case),
        can_act=can_act_now(user, case), hospitals=hospitals, timeline=timeline,
        coordinators=users_with_role(db, "coordinator"), locals_=users_with_role(db, "local_coordinator"),
        staff=list(db.scalars(select(User).where(User.active.is_(True), User.role != "hospital"))),
        overdue=is_overdue(case), selected=db.get(Quotation, case.selected_quotation_id) if case.selected_quotation_id else None,
        patient_online=hub.is_patient_online(case.patient_id),
        consult_calls={cs.consultation_id: cs for cs in case.call_sessions if cs.consultation_id and cs.status in ("scheduled", "active")},
    )


@router.post("/cases/{case_id}/act/{name}")
async def case_action(case_id: int, name: str, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(current_user)):
    form = await read_form(request)
    if user.role == "hospital":
        case = db.get(Case, case_id)
        if not case or not can_view_case(user, case) or name != "hospital_partner_response":
            raise Forbidden("You do not have access to this case.")
        target = "/hospital-portal"
    else:
        case = get_case_or_403(db, user, case_id)
        target = f"/cases/{case_id}"
    try:
        flash(request, perform(db, user, case, name, form))
    except WorkflowError as e:
        db.rollback()
        flash(request, str(e), "err")
    anchor = re.sub(r"[^A-Za-z0-9_-]", "", str(form.get("_anchor") or ""))[:40]
    if anchor and not db.get(Case, case_id).is_closed:
        target += f"#{anchor}"
    return back(target)


@router.get("/documents/{doc_id}")
def download_document(doc_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    d = db.get(Document, doc_id)
    if not d:
        raise Forbidden("Document not found.")
    case = d.case
    allowed = can_view_case(user, case) and (
        can_see(user, "clinical") or user.role == "hospital"
        or (user.role == "local_coordinator" and d.category in ("Discharge summary", "Passport / ID",
                                                                "Hospital confirmation letter")))
    if not allowed:
        raise Forbidden("You do not have access to this document.")
    path = (config.UPLOAD_DIR / d.stored_name).resolve()
    if path.parent != config.UPLOAD_DIR.resolve() or not path.is_file():
        raise Forbidden("Document not found.")
    audit(db, user, "document_downloaded", "document", d.id, case.id, d.filename)
    db.commit()
    # Always a download, never rendered in the portal's origin; the sandbox CSP neutralises any active content.
    return FileResponse(path, media_type=d.content_type or "application/octet-stream", filename=d.filename,
                        content_disposition_type="attachment",
                        headers={"Content-Security-Policy": "sandbox; default-src 'none'"})


# ---------------------------------------------------------------- hospitals
@router.get("/hospitals")
def hospitals(request: Request, db: Session = Depends(get_db),
              user: User = Depends(require_roles("admin", "manager", "coordinator"))):
    rows = list(db.scalars(select(Hospital).order_by(Hospital.name)))
    stats = {}
    for h in rows:
        subs = list(db.scalars(select(HospitalSubmission).where(HospitalSubmission.hospital_id == h.id)))
        responded = [s for s in subs if s.responded_at]
        avg = (sum((s.responded_at - s.submitted_at).total_seconds() for s in responded) / len(responded) / 3600
               if responded else None)
        stats[h.id] = dict(total=len(subs), open=sum(1 for s in subs if s.status not in ("review_completed", "unable_to_accept")),
                           declined=sum(1 for s in subs if s.status == "unable_to_accept"), avg_hours=avg)
    return render(request, "hospitals.html", user, db, rows=rows, stats=stats)


@router.post("/hospitals")
async def hospital_save(request: Request, db: Session = Depends(get_db),
                        user: User = Depends(require_roles("admin", "manager"))):
    form = await request.form()
    hid = str(form.get("id") or "")
    h = db.get(Hospital, int(hid)) if hid.isdigit() else Hospital()
    name = str(form.get("name", "")).strip()
    if not name:
        flash(request, "Hospital name is required.", "err")
        return back("/hospitals")
    h.name = name
    for f in ("city", "country", "specialties", "accreditation", "contact_email", "notes"):
        setattr(h, f, str(form.get(f, "")).strip())
    try:
        h.review_sla_days = max(1, int(form.get("review_sla_days") or 3))
    except ValueError:
        h.review_sla_days = 3
    h.active = form.get("active") == "on"
    if not h.id:
        db.add(h)
    db.flush()
    audit(db, user, "hospital_saved", "hospital", h.id, None, h.name)
    db.commit()
    flash(request, f"{h.name} saved.")
    return back("/hospitals")


# ---------------------------------------------------------------- hospital partner portal
@router.get("/hospital-portal")
def hospital_portal(request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("hospital"))):
    subs = list(db.scalars(select(HospitalSubmission).where(HospitalSubmission.hospital_id == user.hospital_id)
                           .order_by(HospitalSubmission.id.desc())))
    return render(request, "hospital_portal.html", user, db, subs=subs)


# ---------------------------------------------------------------- tasks
@router.get("/tasks")
def tasks(request: Request, view: str = "mine", db: Session = Depends(get_db),
          user: User = Depends(require_roles(*STAFF_ROLES))):
    stmt = select(Task).order_by(Task.status, Task.due_at.is_(None), Task.due_at)
    if view == "all" and user.role in ("admin", "manager"):
        pass
    else:
        stmt = stmt.where(Task.assignee_id == user.id)
    rows = list(db.scalars(stmt.limit(300)))
    fstmt = select(FollowUp).where(FollowUp.done.is_(False)).order_by(FollowUp.due_at)
    followups = [f for f in db.scalars(fstmt) if can_view_case(user, f.case)] if user.role != "finance" else []
    return render(request, "tasks.html", user, db, rows=rows, view=view, followups=followups)


@router.post("/tasks/{task_id}")
async def task_update(task_id: int, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(require_roles(*STAFF_ROLES))):
    t = db.get(Task, task_id)
    if not t or (t.assignee_id != user.id and user.role not in ("admin", "manager")):
        raise Forbidden("Not your task.")
    form = await request.form()
    status = form.get("status")
    if status in ("open", "done", "cancelled"):
        t.status = status
        audit(db, user, f"task_{status}", "task", t.id, t.case_id, t.title)
        db.commit()
    return back(safe_redirect(str(form.get("next") or ""), "/tasks"))


# ---------------------------------------------------------------- finance
@router.get("/finance")
def finance(request: Request, db: Session = Depends(get_db),
            user: User = Depends(require_roles("admin", "manager", "finance"))):
    payments = list(db.scalars(select(Payment).order_by(Payment.id.desc()).limit(200)))
    invoices = list(db.scalars(select(Invoice).order_by(Invoice.id.desc()).limit(200)))
    queue = [c for c in db.scalars(select(Case).where(Case.step.in_([5, 7, 12])).order_by(Case.step_entered_at))]
    totals = dict(
        verified=sum(p.amount for p in payments if p.verified),
        unverified=sum(p.amount for p in payments if not p.verified),
        invoiced=sum(i.amount for i in invoices),
    )
    return render(request, "finance.html", user, db, payments=payments, invoices=invoices, queue=queue, totals=totals)


@router.post("/invoices/{inv_id}")
async def invoice_update(inv_id: int, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(require_roles("admin", "manager", "finance"))):
    inv = db.get(Invoice, inv_id)
    form = await request.form()
    if inv and form.get("status") in ("issued", "paid", "void"):
        inv.status = str(form.get("status"))
        audit(db, user, "invoice_status", "invoice", inv.id, inv.case_id, f"{inv.ref}: {inv.status}")
        db.commit()
    return back("/finance")


# ---------------------------------------------------------------- notifications
@router.get("/notifications")
def notifications(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    rows = list(db.scalars(select(StaffNotification).where(StaffNotification.user_id == user.id)
                           .order_by(StaffNotification.id.desc()).limit(200)))
    return render(request, "notifications.html", user, db, rows=rows)


@router.get("/notifications/{nid}")
def notification_open(nid: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    n = db.get(StaffNotification, nid)
    if not n or n.user_id != user.id:
        return back("/notifications")
    n.read = True
    db.commit()
    return back(n.link or "/notifications")


@router.post("/notifications/read-all")
def notifications_read(db: Session = Depends(get_db), user: User = Depends(current_user)):
    for n in db.scalars(select(StaffNotification).where(StaffNotification.user_id == user.id,
                                                        StaffNotification.read.is_(False))):
        n.read = True
    db.commit()
    return back("/notifications")


# ---------------------------------------------------------------- users
@router.get("/users")
def users(request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("admin"))):
    rows = list(db.scalars(select(User).order_by(User.role, User.name)))
    return render(request, "users.html", user, db, rows=rows, roles=ROLES,
                  hospitals=list(db.scalars(select(Hospital).order_by(Hospital.name))))


@router.post("/users")
async def user_save(request: Request, db: Session = Depends(get_db), user: User = Depends(require_roles("admin"))):
    form = await request.form()
    uid = str(form.get("id") or "")
    email = str(form.get("email", "")).strip().lower()
    role = str(form.get("role", ""))
    if role not in ROLES or not email or not str(form.get("name", "")).strip():
        flash(request, "Name, email and a valid role are required.", "err")
        return back("/users")
    target = db.get(User, int(uid)) if uid.isdigit() else None
    clash = db.scalar(select(User).where(func.lower(User.email) == email))
    if clash and (not target or clash.id != target.id):
        flash(request, "A user with this email already exists.", "err")
        return back("/users")
    password = str(form.get("password", ""))
    if password or not target:
        problem = password_problem(password, config.STAFF_MIN_PASSWORD, email, str(form.get("name", "")))
        if problem:
            flash(request, problem, "err")
            return back("/users")
    if not target:
        target = User(email=email, name="", role=role, password_hash=hash_password(password),
                      password_changed_at=utcnow())
        db.add(target)
    elif password:
        target.password_hash = hash_password(password)
        target.password_changed_at = utcnow()
        audit(db, user, "password_set_by_admin", "user", target.id, None, target.email, ip=client_ip(request))
    record_success(target)  # saving a user also clears a sign-in lockout
    if target.id == user.id and (role != "admin" or form.get("active") != "on"):
        flash(request, "You cannot remove your own admin access.", "err")
        db.rollback()
        return back("/users")
    target.email, target.name, target.role = email, str(form.get("name")).strip(), role
    hid = str(form.get("hospital_id") or "")
    target.hospital_id = int(hid) if role == "hospital" and hid.isdigit() else None
    if role == "hospital" and not target.hospital_id:
        flash(request, "Hospital partner users must be linked to a hospital.", "err")
        db.rollback()
        return back("/users")
    target.active = form.get("active") == "on"
    db.flush()
    audit(db, user, "user_saved", "user", target.id, None, f"{target.email} role={role} active={target.active}",
          ip=client_ip(request))
    db.commit()
    if target.id == user.id:  # a password change ends other sessions, but keeps this one
        request.session["pw"] = password_stamp(target.password_hash)
    flash(request, f"User {target.email} saved.")
    return back("/users")


# ---------------------------------------------------------------- settings
@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(require_roles("admin", "manager"))):
    values = {k: get_setting(db, k) for k in DEFAULT_SETTINGS}
    return render(request, "settings.html", user, db, values=values, sla=step_sla_hours(db))


@router.post("/settings")
async def settings_save(request: Request, db: Session = Depends(get_db),
                        user: User = Depends(require_roles("admin"))):
    form = await request.form()
    try:
        for k in ("no_reply_days", "followup_days", "followup_weeks", "min_quotes", "max_quotes"):
            v = int(form.get(k))
            if v < 1:
                raise ValueError
            set_setting(db, k, str(v))
        if int(form.get("min_quotes")) > int(form.get("max_quotes")):
            raise ValueError
        if form.get("deposit_percent") not in (None, ""):
            dep = int(form.get("deposit_percent"))
            if not 1 <= dep <= 100:
                raise ValueError
            set_setting(db, "deposit_percent", str(dep))
        sla = {str(s): max(0, int(form.get(f"sla_{s}") or 0)) for s in range(2, 13)}
        set_setting(db, "step_sla_hours", json.dumps(sla))
    except (TypeError, ValueError):
        db.rollback()
        flash(request, "All settings must be positive whole numbers, the deposit 1-100%, and min quotes <= max quotes.", "err")
        return back("/settings")
    audit(db, user, "settings_saved", "settings", None, None, json.dumps(dict(form)))
    db.commit()
    flash(request, "Settings saved.")
    return back("/settings")


# ---------------------------------------------------------------- audit
@router.get("/audit")
def audit_page(request: Request, q: str = "", action: str = "", db: Session = Depends(get_db),
               user: User = Depends(require_roles("admin", "manager"))):
    stmt = select(AuditLog).order_by(AuditLog.id.desc())
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(AuditLog.actor.ilike(like), AuditLog.detail.ilike(like)))
    if action:
        stmt = stmt.where(AuditLog.action == action)
    rows = list(db.scalars(stmt.limit(500)))
    actions = [a for (a,) in db.execute(select(AuditLog.action).distinct().order_by(AuditLog.action))]
    case_refs = dict(db.execute(select(Case.id, Case.ref)).all())
    return render(request, "audit.html", user, db, rows=rows, q=q, action=action, actions=actions, case_refs=case_refs)


# ---------------------------------------------------------------- public enquiry form (website entry points)
def _public_form_enabled() -> None:
    if not config.PUBLIC_FORM_ENABLED:  # production websites post to /api/public/enquiries instead
        raise Forbidden("This page is not available.")


@router.get("/enquire")
def public_form(request: Request, source: str = "homepage", db: Session = Depends(get_db)):
    _public_form_enabled()
    if source not in ENTRY_POINTS:
        source = "homepage"
    return render(request, "public_enquiry.html", None, source=source, sources=ENTRY_POINTS, done=None)


@router.post("/enquire")
async def public_submit(request: Request, db: Session = Depends(get_db)):
    _public_form_enabled()
    ip = client_ip(request)
    if PUBLIC_FORM_LIMIT.blocked(ip):
        return render(request, "public_enquiry.html", None, source="homepage", sources=ENTRY_POINTS, done=None,
                      error="Too many enquiries from your network. Please try again in a minute.")
    PUBLIC_FORM_LIMIT.hit(ip)
    form = await request.form()
    data = {k: str(v)[:10000] for k, v in form.items() if isinstance(v, str)}
    data["channel"] = "web"
    if data.get("source_page") not in ENTRY_POINTS:
        data["source_page"] = "homepage"
    data.pop("enquiry_type", None)
    try:
        enq, case, returning = create_enquiry(db, data, None)
        db.commit()
        ai_summary.queue(case.id)
    except WorkflowError as e:
        db.rollback()
        return render(request, "public_enquiry.html", None, source=data["source_page"], sources=ENTRY_POINTS,
                      done=None, error=str(e))
    # The activation link goes to the patient's email. It is shown on screen only in demo mode, and never
    # when the email matched an existing patient (anyone could type someone else's email).
    show_link = config.DEMO_MODE and not returning and not enq.patient.account_activated
    return render(request, "public_enquiry.html", None, source=data["source_page"], sources=ENTRY_POINTS,
                  done=case.ref, token=enq.patient.activation_token if show_link else "")
