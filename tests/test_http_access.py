"""Tests for the HTTP transport's access checks."""

import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from synology_mcp import config, server
from synology_mcp.access import CloudflareAccessMiddleware, normalise_team_domain

TEAM = "example.cloudflareaccess.com"
AUD = "aud-tag-123"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def token(key=KEY, **overrides):
    now = int(time.time())
    claims = {"iss": f"https://{TEAM}", "aud": [AUD], "iat": now, "exp": now + 60,
              "email": "jim@example.com"} | overrides
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm="RS256")


async def inner(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"inner"})


def client(**kwargs):
    app = CloudflareAccessMiddleware(inner, TEAM, AUD, key_resolver=lambda _t: KEY.public_key(),
                                     **kwargs)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nas.test")


async def get(headers=None, path="/mcp", **kwargs):
    async with client(**kwargs) as c:
        return await c.get(path, headers=headers or {})


async def test_valid_token_is_let_through():
    response = await get({"Cf-Access-Jwt-Assertion": token()})
    assert response.status_code == 200 and response.text == "inner"


@pytest.mark.parametrize("bad", [
    None,
    "not-a-jwt",
    token(key=OTHER_KEY),
    token(aud=["someone-else"]),
    token(iss="https://evil.cloudflareaccess.com"),
    token(exp=int(time.time()) - 10),
    token(exp=None),
    jwt.encode({"iss": f"https://{TEAM}", "aud": [AUD]}, "secret", algorithm="HS256"),
])
async def test_missing_or_invalid_tokens_are_refused(bad):
    headers = {"Cf-Access-Jwt-Assertion": bad} if bad else {}
    response = await get(headers)
    assert response.status_code == 403 and "inner" not in response.text


async def test_email_allow_list():
    allowed = frozenset({"jim@example.com"})
    ok = await get({"Cf-Access-Jwt-Assertion": token(email="Jim@Example.com")},
                   allowed_emails=allowed)
    assert ok.status_code == 200
    for email in ("mallory@example.com", None):
        refused = await get({"Cf-Access-Jwt-Assertion": token(email=email)},
                            allowed_emails=allowed)
        assert refused.status_code == 403


async def test_health_endpoint_needs_no_token_and_reveals_nothing():
    response = await get(path="/healthz")
    assert response.status_code == 200 and response.json() == {"status": "ok"}


def test_team_domain_forms():
    for value in ("example", "example.cloudflareaccess.com",
                  "https://example.cloudflareaccess.com/"):
        assert normalise_team_domain(value) == TEAM


def test_http_app_refuses_to_start_without_auth(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_HOSTS", ("nas.example.com",))
    monkeypatch.setattr(config, "CF_ACCESS_TEAM_DOMAIN", "")
    monkeypatch.setattr(config, "CF_ACCESS_AUD", "")
    monkeypatch.setattr(config, "ALLOW_UNAUTHENTICATED", False)
    with pytest.raises(RuntimeError, match="without authentication"):
        server.build_http_app()
    monkeypatch.setattr(config, "ALLOWED_HOSTS", ())
    with pytest.raises(RuntimeError, match="MCP_ALLOWED_HOSTS"):
        server.build_http_app()
