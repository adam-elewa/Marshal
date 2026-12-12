import os
import stat

from fastapi import FastAPI
from fastapi.testclient import TestClient

from marshal_app.auth import COOKIE_NAME, TokenAuthMiddleware, ensure_auth_token, token_path
from marshal_app.config import Settings

TOKEN = "s3cret-token"


def _client() -> TestClient:
    app = FastAPI()

    @app.get("/api/thing")
    def thing():
        return {"ok": True}

    @app.post("/api/write")
    def write():
        return {"wrote": True}

    return TestClient(TokenAuthMiddleware(app, TOKEN), follow_redirects=False)


def test_no_token_is_rejected():
    c = _client()
    r = c.get("/api/thing")
    assert r.status_code == 401
    assert "token" in r.json()["detail"]
    assert c.post("/api/write").status_code == 401


def test_browser_gets_sign_in_page():
    r = _client().get("/api/thing", headers={"accept": "text/html"})
    assert r.status_code == 401
    assert "<form" in r.text and 'name=token' in r.text


def test_bearer_header_works_and_wrong_one_does_not():
    c = _client()
    assert c.get("/api/thing", headers={"Authorization": f"Bearer {TOKEN}"}).json() == {"ok": True}
    assert c.get("/api/thing", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_login_form_sets_strict_cookie():
    c = _client()
    r = c.post("/login", data={"token": TOKEN, "next": "/api/thing"})
    assert r.status_code == 303
    assert r.headers["location"] == "/api/thing"
    cookie = r.headers["set-cookie"]
    assert f"{COOKIE_NAME}={TOKEN}" in cookie and "SameSite=Strict" in cookie and "HttpOnly" in cookie
    c.cookies.set(COOKIE_NAME, TOKEN)
    assert c.get("/api/thing").json() == {"ok": True}


def test_login_rejects_wrong_token_and_open_redirects():
    c = _client()
    assert c.post("/login", data={"token": "bad", "next": "/"}).status_code == 401
    r = c.post("/login", data={"token": TOKEN, "next": "//evil.example/x"})
    assert r.headers["location"] == "/"
    r = c.post("/login", data={"token": TOKEN, "next": "https://evil.example"})
    assert r.headers["location"] == "/"


def test_token_link_sets_cookie_and_strips_token():
    r = _client().get(f"/api/thing?token={TOKEN}&case_id=3")
    assert r.status_code == 303
    assert r.headers["location"] == "/api/thing?case_id=3"
    assert TOKEN in r.headers["set-cookie"]


def test_token_generated_once_with_private_mode(tmp_path):
    s = Settings(data_dir=tmp_path, auth_token=None)
    tok = ensure_auth_token(s)
    assert tok and len(tok) > 20
    assert stat.S_IMODE(os.stat(token_path(s)).st_mode) == 0o600
    assert ensure_auth_token(Settings(data_dir=tmp_path, auth_token=None)) == tok


def test_auth_disabled_returns_none(tmp_path):
    assert ensure_auth_token(Settings(data_dir=tmp_path, auth_disabled=True)) is None


def test_default_host_is_loopback(monkeypatch):
    monkeypatch.delenv("MARSHAL_HOST", raising=False)
    monkeypatch.delenv("MARSHALOSS_HOST", raising=False)
    assert Settings().host == "127.0.0.1"


def test_api_key_style_headers_work():
    c = _client()
    for h in ({"X-API-Key": TOKEN}, {"api-key": TOKEN}, {"Authorization": TOKEN},
              {"Authorization": f"Token {TOKEN}"}):
        assert c.get("/api/thing", headers=h).status_code == 200, h
    assert c.get("/api/thing", headers={"X-API-Key": "wrong"}).status_code == 401
    assert c.get("/api/thing", headers={"Authorization": "Basic abc"}).status_code == 401
