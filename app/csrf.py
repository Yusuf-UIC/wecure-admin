"""Cross-site request protection for cookie-authenticated forms.

Browsers send an Origin (or at least a Referer) header with every form POST. A state-changing request
whose origin is a different site is rejected, so another website cannot submit forms using a signed-in
user's cookie. Paths listed in `exempt` (the public intake API, which websites call cross-origin on
purpose) are skipped. Requests without either header (curl, server-to-server) carry no browser cookie
risk and are allowed - except with require_source (production), where a request that carries a cookie
must also say where it came from.
"""
from urllib.parse import urlsplit

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class OriginCheckMiddleware:
    def __init__(self, app: ASGIApp, exempt: tuple[str, ...] = (), trusted: tuple[str, ...] = (),
                 require_source: bool = False):
        self.app = app
        self.exempt = exempt
        self.trusted = {t.rstrip("/") for t in trusted if t}
        self.require_source = require_source

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in SAFE_METHODS \
                and not scope["path"].startswith(self.exempt):
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            source = headers.get("origin") or headers.get("referer")
            if source == "null" or (not source and self.require_source and "cookie" in headers):
                await PlainTextResponse("Cross-site request blocked.", status_code=403)(scope, receive, send)
                return
            if source:
                parts = urlsplit(source)
                origin = f"{parts.scheme}://{parts.netloc}"
                host = headers.get("host", "")
                if parts.netloc != host and origin not in self.trusted:
                    await PlainTextResponse("Cross-site request blocked.", status_code=403)(scope, receive, send)
                    return
        await self.app(scope, receive, send)
