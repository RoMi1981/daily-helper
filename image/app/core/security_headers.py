"""Response headers that limit what a foreign page or injected markup can do.

No script-src: the templates use inline handlers and scripts throughout, so it
would need 'unsafe-inline' and stop nothing. The directives below work without
touching them.
"""

from starlette.middleware.base import BaseHTTPMiddleware

_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    # 'self', not 'none': the PotD widget shows PDFs in an iframe of this app.
    "X-Frame-Options": "SAMEORIGIN",
    "Content-Security-Policy": "frame-ancestors 'self'; base-uri 'self'; object-src 'none'; form-action 'self'",
    # Not no-referrer: that would turn the Origin of our own forms into "null",
    # which the CSRF check refuses.
    "Referrer-Policy": "same-origin",
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        for name, value in _HEADERS.items():
            response.headers.setdefault(name, value)
        return response
