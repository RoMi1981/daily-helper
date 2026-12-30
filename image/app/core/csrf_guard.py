"""Stateless CSRF mitigation via Origin/Referer header validation.

No session/login system exists in this app (auth is expected to be handled
by a reverse proxy in front of the container, see HANDOVER.md), so
session-tied CSRF tokens aren't applicable. Instead, reject cross-origin
state-changing requests by comparing the Origin (or Referer as fallback)
header against the request's own Host.

`Origin: null` is refused as well: a page can make the browser send it (a form
under `referrer: no-referrer`, a sandboxed iframe, a data: document), so letting
it pass left the whole check open. A request with neither header does not come
from a browser form (curl, scripts, MCP clients) and stays allowed.
"""

from urllib.parse import urlparse

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# The Floccus API checks its own username and password on every request. It is called
# by a browser extension, whose origin is `null` or something like
# `chrome-extension://<id>`; the latter cannot be sent by a website.
_OWN_AUTH_PREFIX = "/index.php/"


def _is_cross_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin == "null" or urlparse(origin or "").scheme.endswith("-extension"):
        return not request.url.path.startswith(_OWN_AUTH_PREFIX)
    source = origin or request.headers.get("referer")
    if not source:
        return request.headers.get("sec-fetch-site") == "cross-site"
    return urlparse(source).netloc != request.headers.get("host", "")


class CsrfOriginMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method in _UNSAFE_METHODS and _is_cross_origin(request):
            return JSONResponse({"detail": "Cross-origin request rejected"}, status_code=403)
        return await call_next(request)
