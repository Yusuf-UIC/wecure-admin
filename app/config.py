import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
# Values already set in the environment win over the .env file.
load_dotenv(BASE_DIR / ".env", override=False)

DATA_DIR = Path(os.getenv("WCG_DATA_DIR", str(BASE_DIR / "data")))
UPLOAD_DIR = DATA_DIR / "uploads"
# PostgreSQL by default (see docker-compose.yml). Any SQLAlchemy URL works, e.g. sqlite:///data/wcg.db.
DATABASE_URL = os.getenv("WCG_DATABASE_URL", "postgresql+psycopg://wcg:wcg_dev_password@127.0.0.1:5433/wcg")
SECRET_KEY = os.getenv("WCG_SECRET_KEY", "dev-only-secret-change-me")
SEED_DEMO = os.getenv("WCG_SEED_DEMO", "1") == "1"
SEED_PASSWORD = os.getenv("WCG_SEED_PASSWORD", "Portal@2026")
# Optional shared key the public website must send in X-Intake-Key when posting enquiries.
INTAKE_API_KEY = os.getenv("WCG_INTAKE_API_KEY", "")
# Where patients reach the patient portal (used in activation links sent to patients).
PATIENT_PORTAL_URL = os.getenv("WCG_PATIENT_PORTAL_URL", "http://wecureglobal.localhost:3000/portal").rstrip("/")
# Keycloak OIDC / RS256 JWKS verification for Next.js Patient Portal API (/api/wecure/portal/*)
KEYCLOAK_JWKS_URL = os.getenv(
    "KEYCLOAK_JWKS_URL",
    "http://localhost:8180/realms/wecureglobal/protocol/openid-connect/certs",
)
KEYCLOAK_ISSUER = os.getenv("KEYCLOAK_ISSUER", "http://localhost:8180/realms/wecureglobal")
KEYCLOAK_AUDIENCE = os.getenv("KEYCLOAK_AUDIENCE", "wecureglobal-web")
# LiveKit WebRTC SFU (defaults match `livekit-server --dev` on local Docker; override in production)
LIVEKIT_URL = os.getenv("LIVEKIT_URL", "ws://localhost:7880").rstrip("/")
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY", "devkey")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "secret")
# Demo/testing only: show patient activation and reset links on screen instead of only emailing them.
DEMO_MODE = os.getenv("WCG_DEMO_MODE", "1") == "1"
ESCALATION_INTERVAL_SECONDS = int(os.getenv("WCG_ESCALATION_INTERVAL", "60"))
# Largest single uploaded file. 50 MB matches the WeCureGlobal website's per-file limit, so every file a
# patient uploads there can be passed on to the case here.
MAX_UPLOAD_MB = max(1, int(os.getenv("WCG_MAX_UPLOAD_MB", "50")))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024


def _flag(name: str, default: bool) -> bool:
    return os.getenv(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- security
# WCG_ENV=production switches on every production safeguard and refuses to start with unsafe settings
# (see validate_production). Development keeps the local demo working over plain http.
ENV = os.getenv("WCG_ENV", "development").strip().lower()
PRODUCTION = ENV == "production"
# Session cookies only travel over HTTPS (on by default in production).
COOKIE_SECURE = _flag("WCG_COOKIE_SECURE", PRODUCTION)
# Host names the portals answer to, comma separated (e.g. admin.wecureglobal.com). "*" = any (development).
ALLOWED_HOSTS = [h.strip() for h in os.getenv("WCG_ALLOWED_HOSTS", "*").split(",") if h.strip()]
# Extra origins allowed to post forms (only needed behind unusual proxies).
TRUSTED_ORIGINS = [o.strip().rstrip("/") for o in os.getenv("WCG_TRUSTED_ORIGINS", "").split(",") if o.strip()]
# Staff sessions end after this much inactivity, and always after the absolute lifetime.
SESSION_IDLE_MINUTES = int(os.getenv("WCG_SESSION_IDLE_MINUTES", "30"))
SESSION_MAX_HOURS = int(os.getenv("WCG_SESSION_MAX_HOURS", "12"))
PATIENT_SESSION_IDLE_MINUTES = int(os.getenv("WCG_PATIENT_SESSION_IDLE_MINUTES", "30"))
PATIENT_SESSION_MAX_HOURS = int(os.getenv("WCG_PATIENT_SESSION_MAX_HOURS", "4"))
# Account lockout after repeated wrong passwords, and a per-IP limit on failed sign-ins.
LOCKOUT_THRESHOLD = int(os.getenv("WCG_LOCKOUT_THRESHOLD", "5"))
LOCKOUT_MINUTES = int(os.getenv("WCG_LOCKOUT_MINUTES", "15"))
IP_FAILED_LOGIN_LIMIT = int(os.getenv("WCG_IP_FAILED_LOGIN_LIMIT", "20"))
# Minimum password length for staff accounts set from now on (existing passwords keep working).
STAFF_MIN_PASSWORD = int(os.getenv("WCG_STAFF_MIN_PASSWORD", "12"))
# Patient activation / password-reset links stop working after this many hours.
ACTIVATION_TTL_HOURS = int(os.getenv("WCG_ACTIVATION_TTL_HOURS", "72"))
# Public enquiry endpoints: requests per client IP per minute.
PUBLIC_RATE_PER_MINUTE = int(os.getenv("WCG_PUBLIC_RATE_PER_MINUTE", "10"))
# Largest request body accepted (uploads are limited separately to MAX_UPLOAD_BYTES).
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 1024 * 1024
# The test enquiry form at /enquire stands in for the website; production websites use the intake API.
PUBLIC_FORM_ENABLED = _flag("WCG_PUBLIC_FORM", not PRODUCTION)
# Interactive API docs (/docs, /openapi.json); hidden in production.
API_DOCS_ENABLED = _flag("WCG_API_DOCS", not PRODUCTION)
# Patient portal "Pay now": demo = built-in test checkout (no real money moves); off = hide it, finance
# records payments by hand as before. Production needs a real card gateway wired in (see SECURITY.md).
PAYMENTS_MODE = os.getenv("WCG_PAYMENTS", "off" if PRODUCTION else "demo").strip().lower()
# Optional separate database URL with schema rights, used only to run migrations at startup. When set,
# WCG_DATABASE_URL can be a least-privilege role (see scripts/setup_db_roles.py).
MIGRATION_DATABASE_URL = os.getenv("WCG_MIGRATION_DATABASE_URL", "")

_DEV_SECRETS = {"", "dev-only-secret-change-me", "change-me-admin", "change-me-patient", "Portal@2026"}


def validate_production(patient_secret: str | None = None) -> None:
    """Refuse to start in production with demo settings or weak secrets."""
    if not PRODUCTION:
        return
    problems = []
    if SECRET_KEY in _DEV_SECRETS or len(SECRET_KEY) < 32:
        problems.append("WCG_SECRET_KEY must be a random value of at least 32 characters")
    if patient_secret is not None and (patient_secret in _DEV_SECRETS or len(patient_secret) < 32
                                       or patient_secret.startswith(SECRET_KEY)):
        problems.append("WCG_PATIENT_SECRET_KEY must be its own random value of at least 32 characters")
    if DEMO_MODE:
        problems.append("WCG_DEMO_MODE must be 0")
    if SEED_DEMO:
        problems.append("WCG_SEED_DEMO must be 0")
    if SEED_PASSWORD in _DEV_SECRETS:
        problems.append("WCG_SEED_PASSWORD must not be the demo password (or create users with "
                        "scripts/create_admin.py)")
    if not INTAKE_API_KEY or len(INTAKE_API_KEY) < 24:
        problems.append("WCG_INTAKE_API_KEY must be set (at least 24 characters)")
    if not COOKIE_SECURE:
        problems.append("WCG_COOKIE_SECURE must be 1 (serve the portals over HTTPS)")
    if ALLOWED_HOSTS == ["*"]:
        problems.append("WCG_ALLOWED_HOSTS must list the portal host names")
    if not PATIENT_PORTAL_URL.startswith("https://"):
        problems.append("WCG_PATIENT_PORTAL_URL must be an https:// address")
    if "wcg_dev_password" in DATABASE_URL or "wcg_dev_password" in MIGRATION_DATABASE_URL:
        problems.append("the database password must not be the development password")
    if PAYMENTS_MODE == "demo":
        problems.append("WCG_PAYMENTS=demo takes no real money; set it to off until a card gateway is connected")
    if problems:
        raise RuntimeError("Unsafe production configuration:\n - " + "\n - ".join(problems))

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
