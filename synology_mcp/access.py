"""Cloudflare Access check for the HTTP transport.

When the server is published through a Cloudflare Tunnel with an Access
application in front, Cloudflare adds a signed ``Cf-Access-Jwt-Assertion``
header to every request it lets through. Verifying that header here means a
request is only served if it really passed the Access policy, even if the
tunnel is later pointed at this origin without a policy by mistake.

Uses PyJWT, which the MCP SDK already depends on.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

import anyio
import jwt

logger = logging.getLogger(__name__)

HEADER = b"cf-access-jwt-assertion"
HEALTH_PATH = "/healthz"


def normalise_team_domain(value: str) -> str:
    """Accept ``myteam``, ``myteam.cloudflareaccess.com`` or a full URL."""
    value = value.strip().removeprefix("https://").removeprefix("http://").strip("/")
    if value and "." not in value:
        value += ".cloudflareaccess.com"
    return value


class CloudflareAccessMiddleware:
    """ASGI middleware that rejects requests without a valid Access JWT."""

    def __init__(
        self,
        app,
        team_domain: str,
        audience: str,
        allowed_emails: frozenset[str] = frozenset(),
        key_resolver: Callable[[str], object] | None = None,
    ):
        self.app = app
        self.issuer = f"https://{normalise_team_domain(team_domain)}"
        self.audience = audience
        self.allowed_emails = frozenset(e.lower() for e in allowed_emails)
        if key_resolver is None:
            client = jwt.PyJWKClient(f"{self.issuer}/cdn-cgi/access/certs", cache_keys=True)
            key_resolver = lambda token: client.get_signing_key_from_jwt(token).key  # noqa: E731
        self._resolve_key = key_resolver

    def _verify(self, token: str) -> dict:
        key = self._resolve_key(token)
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=self.audience,
            issuer=self.issuer,
            options={"require": ["exp", "iat", "aud", "iss"]},
        )
        if self.allowed_emails:
            email = str(claims.get("email", "")).lower()
            if email not in self.allowed_emails:
                raise PermissionError("identity is not on the allow-list")
        return claims

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") == HEALTH_PATH:
            await _respond(send, 200, {"status": "ok"})
            return
        token = dict(scope.get("headers") or []).get(HEADER, b"").decode("latin-1")
        if not token:
            await _respond(send, 403, {"error": "missing Cloudflare Access token"})
            return
        try:
            # Key lookup may fetch the JWKS over the network, so keep it off the loop.
            await anyio.to_thread.run_sync(self._verify, token)
        except Exception as exc:  # any failure means "not authorised"
            logger.warning("Rejected request: %s: %s", type(exc).__name__, exc)
            await _respond(send, 403, {"error": "invalid Cloudflare Access token"})
            return
        await self.app(scope, receive, send)


async def _respond(send, status: int, body: dict) -> None:
    payload = json.dumps(body).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": payload})
