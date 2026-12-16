import time
from types import SimpleNamespace

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from marshal_app.auth import CloudflareAccessVerifier, TokenAuthMiddleware

TEAM = "team.cloudflareaccess.com"
AUD = "aud-tag-123"
TOKEN = "marshal-token"

_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_other = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _FakeJwks:
    """Stands in for Cloudflare's certs endpoint: always returns the team's public key."""

    def get_signing_key_from_jwt(self, _token):
        return SimpleNamespace(key=_key.public_key())


def _pass(key=_key, aud=AUD, iss=f"https://{TEAM}", email="me@example.com", exp_in=600):
    now = int(time.time())
    claims = {"aud": [aud], "iss": iss, "email": email, "iat": now, "exp": now + exp_in, "sub": "u1"}
    return jwt.encode(claims, key, algorithm="RS256")


def _client(emails=None, with_cf=True):
    app = FastAPI()

    @app.get("/api/thing")
    def thing():
        return {"ok": True}

    @app.post("/mcp")
    def mcp():
        return {"mcp": True}

    cf = CloudflareAccessVerifier(TEAM, AUD, allowed_emails=emails, jwks_client=_FakeJwks()) if with_cf else None
    return TestClient(TokenAuthMiddleware(app, TOKEN, cf_access=cf), follow_redirects=False)


def _get(c, assertion):
    return c.get("/api/thing", headers={"Cf-Access-Jwt-Assertion": assertion})


def test_valid_cloudflare_pass_skips_marshal_login():
    assert _get(_client(), _pass()).json() == {"ok": True}


def test_forged_expired_or_misdirected_passes_are_rejected():
    c = _client()
    assert _get(c, _pass(key=_other)).status_code == 401          # not signed by Cloudflare
    assert _get(c, _pass(aud="some-other-app")).status_code == 401  # another Access app
    assert _get(c, _pass(iss="https://evil.cloudflareaccess.com")).status_code == 401
    assert _get(c, _pass(exp_in=-60)).status_code == 401           # expired
    assert _get(c, "not-a-jwt").status_code == 401


def test_email_allowlist():
    c = _client(emails={"me@example.com"})
    assert _get(c, _pass(email="ME@example.com")).status_code == 200
    assert _get(c, _pass(email="someone@else.com")).status_code == 401


def test_header_ignored_when_cloudflare_not_configured():
    assert _get(_client(with_cf=False), _pass()).status_code == 401


def test_mcp_needs_the_token_even_with_a_valid_pass():
    c = _client()
    for path in ("/mcp", "/mcp/"):
        assert c.post(path, headers={"Cf-Access-Jwt-Assertion": _pass()}).status_code == 401, path
    assert c.post("/mcp", headers={"Authorization": f"Bearer {TOKEN}"}).json() == {"mcp": True}


def test_token_still_works_alongside():
    c = _client()
    assert c.get("/api/thing", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert c.get("/api/thing").status_code == 401
