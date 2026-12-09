import asyncio
import contextlib
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import config
from .csrf import OriginCheckMiddleware
from .hardening import BodySizeLimitMiddleware, SecurityHeadersMiddleware
from .db import SessionLocal
from .migrate import upgrade_db
from .realtime import hub
from .routers import api, patient_portal_api, reports, ui
from .security import Forbidden, LoginRequired
from .seed import seed
from .services import run_escalations
from .templating import templates

log = logging.getLogger("wcg")


async def _escalation_loop():
    while True:
        await asyncio.sleep(config.ESCALATION_INTERVAL_SECONDS)
        try:
            with SessionLocal() as db:
                counts = run_escalations(db)
                if any(counts.values()):
                    log.info("escalations: %s", counts)
        except Exception:  # keep the loop alive
            log.exception("escalation job failed")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    config.validate_production()
    upgrade_db()
    with SessionLocal() as db:
        seed(db)
        run_escalations(db)
    hub.set_loop(asyncio.get_running_loop())
    hub.start_pg_listener()
    task = asyncio.create_task(_escalation_loop()) if config.ESCALATION_INTERVAL_SECONDS > 0 else None
    yield
    hub.stop_pg_listener()
    if task:
        task.cancel()


config.validate_production()  # fail fast on import too, before serving anything
_docs = config.API_DOCS_ENABLED
app = FastAPI(title="WCG Internal Admin Portal", version="1.0.0", lifespan=lifespan,
              docs_url="/docs" if _docs else None, redoc_url="/redoc" if _docs else None,
              openapi_url="/openapi.json" if _docs else None)
# Middleware runs outermost-last: host check -> security headers -> size limit -> cross-site check -> session.
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, same_site="lax", https_only=config.COOKIE_SECURE,
                   session_cookie="__Host-wcg_session" if config.COOKIE_SECURE else "wcg_session",
                   max_age=config.SESSION_MAX_HOURS * 3600)
# The public intake API is called cross-origin by the website on purpose (it uses the intake key, not
# cookies); staff forms are not.
app.add_middleware(OriginCheckMiddleware, exempt=("/api/public/", "/api/wecure/portal/"), trusted=tuple(config.TRUSTED_ORIGINS),
                   require_source=config.PRODUCTION)
app.add_middleware(BodySizeLimitMiddleware, max_bytes=config.MAX_REQUEST_BYTES)
app.add_middleware(SecurityHeadersMiddleware, hsts=config.COOKIE_SECURE)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)
app.mount("/static", StaticFiles(directory=str(config.BASE_DIR / "app" / "static")), name="static")
app.include_router(api.router)
app.include_router(patient_portal_api.router)
app.include_router(ui.router)
app.include_router(reports.router)


@app.exception_handler(LoginRequired)
async def _login_required(request: Request, exc: LoginRequired):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "Not authenticated"}, status_code=401)
    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


@app.exception_handler(Forbidden)
async def _forbidden(request: Request, exc: Forbidden):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": exc.message}, status_code=403)
    return templates.TemplateResponse(request, "error.html", {"message": exc.message, "user": None},
                                      status_code=403)


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True}
