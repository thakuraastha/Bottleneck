"""Service-to-service authentication for the A2A supplier-research endpoint.

The endpoint triggers model calls, so it must not be callable anonymously.
Set ``BOTTLENECK_A2A_SERVICE_TOKEN`` when the A2A server runs in a separate
process; otherwise a random per-process token is generated and shared by the
in-process client and server.
"""

from __future__ import annotations

import hmac
import secrets

from app.config import get_settings

HEADER = "authorization"
_process_token: str | None = None


def service_token() -> str:
    global _process_token
    configured = get_settings().a2a_service_token
    if configured is not None and configured.get_secret_value():
        return configured.get_secret_value()
    if _process_token is None:
        _process_token = secrets.token_urlsafe(32)
    return _process_token


class A2AServiceAuthMiddleware:
    """ASGI middleware: every A2A request must carry the service bearer token."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope.get("headers", [])}
        supplied = headers.get(HEADER, "")
        expected = f"Bearer {service_token()}"
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            body = b'{"detail":"A2A service token required"}'
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)
