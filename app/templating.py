from datetime import datetime

from fastapi.templating import Jinja2Templates

from . import config, workflow
from .config import BASE_DIR
from .models import utcnow

templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))


def fmt_dt(value, with_time=True):
    if not value:
        return "-"
    if isinstance(value, str):
        return value
    return value.strftime("%d %b %Y %H:%M" if with_time else "%d %b %Y")


def ago(value: datetime | None) -> str:
    if not value:
        return "-"
    secs = (utcnow() - value).total_seconds()
    future = secs < 0
    secs = abs(secs)
    if secs < 60:
        s = "just now" if not future else "in <1 min"
        return s
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            n = int(secs // size)
            return f"in {n}{unit}" if future else f"{n}{unit} ago"
    return "-"


def money(value, currency="USD"):
    if value is None:
        return "-"
    return f"{currency} {value:,.2f}"


NAV = [
    ("Overview", [("dashboard", "Dashboard", "/", None)]),
    ("Patient operations", [
        ("enquiries", "Enquiries", "/enquiries", {"admin", "manager", "coordinator"}),
        ("patients", "Patients", "/patients", {"admin", "manager", "coordinator"}),
        ("cases", "Case management", "/cases", workflow.STAFF_ROLES),
    ]),
    ("Healthcare network", [
        ("hospitals", "Hospitals", "/hospitals", {"admin", "manager", "coordinator"}),
        ("hospital-portal", "Hospital portal", "/hospital-portal", {"hospital"}),
    ]),
    ("Work", [
        ("tasks", "Tasks & follow-ups", "/tasks", workflow.STAFF_ROLES),
        ("finance", "Payments & invoices", "/finance", {"admin", "manager", "finance"}),
        ("notifications", "Notifications", "/notifications", None),
    ]),
    ("Administration", [
        ("users", "Team & users", "/users", {"admin"}),
        ("settings", "Settings", "/settings", {"admin", "manager"}),
        ("reports", "Reports", "/reports", {"admin", "manager"}),
        ("audit", "Audit trail", "/audit", {"admin", "manager"}),
    ]),
]


def nav_for(role: str):
    out = []
    for section, items in NAV:
        visible = [i for i in items if i[3] is None or role in i[3]]
        if visible:
            out.append((section, visible))
    return out


templates.env.filters["dt"] = fmt_dt
templates.env.filters["ago"] = ago
templates.env.filters["money"] = money
templates.env.globals["portal_url"] = config.PATIENT_PORTAL_URL
templates.env.globals.update(
    wf=workflow, nav_for=nav_for, now=utcnow, patient_stage=workflow.patient_stage,
)
