"""Access token for the Marshal server (web UI, REST, file links and MCP).

Every request must carry the token, either in a header (``Authorization: Bearer
<token>``, or ``X-API-Key`` / ``api-key`` for clients with a plain API-key field) or as
the ``marshal_token`` cookie (the browser, set once
from the sign-in page or a ``?token=`` link). The cookie is ``SameSite=Strict``,
so other websites cannot make the browser send it (no cross-site writes).

The token comes from ``MARSHAL_AUTH_TOKEN`` or, if unset, is generated once
and kept in ``<data_dir>/auth_token`` (mode 600). ``MARSHAL_AUTH_DISABLED=true``
turns auth off for people who really want an open server.
"""

from __future__ import annotations

import html
import os
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

from .config import Settings

COOKIE_NAME = "marshal_token"
TOKEN_FILE_NAME = "auth_token"
# Paths reachable without a token: only the sign-in page itself.
_PUBLIC_PATHS = frozenset({"/login"})


def token_path(settings: Settings) -> Path:
    return settings.data_dir / TOKEN_FILE_NAME


def ensure_auth_token(settings: Settings) -> str | None:
    """Return the server token, creating and saving one on first use. None when auth is off."""
    if settings.auth_disabled:
        return None
    if settings.auth_token:
        return settings.auth_token
    p = token_path(settings)
    if p.is_file():
        tok = p.read_text(encoding="utf-8").strip()
        if tok:
            settings.auth_token = tok
            return tok
    p.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(tok + "\n")
    settings.auth_token = tok
    return tok


def _cookie_value(headers: list[tuple[bytes, bytes]]) -> str | None:
    for k, v in headers:
        if k.lower() != b"cookie":
            continue
        for part in v.decode("latin-1").split(";"):
            name, _, val = part.strip().partition("=")
            if name == COOKIE_NAME:
                return val
    return None


# Header names MCP clients use for a static API key. Some clients don't document
# which header their "API Key" option sends, so accept the common ones.
_KEY_HEADERS = (b"x-api-key", b"api-key", b"x-marshal-token")


def _header_tokens(headers: list[tuple[bytes, bytes]]) -> list[str]:
    """Every token-looking value in the request headers (checked in constant time)."""
    out: list[str] = []
    for k, v in headers:
        name = k.lower()
        if name == b"authorization":
            val = v.decode("latin-1").strip()
            scheme, _, rest = val.partition(" ")
            out.append(rest.strip() if scheme.lower() in ("bearer", "token") and rest else val)
        elif name in _KEY_HEADERS:
            out.append(v.decode("latin-1").strip())
    return out


def _ok(given: str | None, token: str) -> bool:
    return bool(given) and secrets.compare_digest(given.encode(), token.encode())


def _wants_html(scope: dict[str, Any]) -> bool:
    if scope.get("method") != "GET":
        return False
    for k, v in scope.get("headers") or []:
        if k.lower() == b"accept":
            return b"text/html" in v
    return False


LOGIN_PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Marshal sign in</title>
<style>
:root{color-scheme:light dark;--bg:#f6f6f4;--fg:#1b1b1b;--card:#fff;--line:#d8d8d4;--muted:#666}
@media (prefers-color-scheme:dark){:root{--bg:#141414;--fg:#eee;--card:#1d1d1d;--line:#333;--muted:#999}}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);
font:15px/1.5 system-ui,sans-serif;padding:16px;box-sizing:border-box}
form{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:24px;max-width:420px;width:100%}
h1{font-size:18px;margin:0 0 8px}p{margin:0 0 16px;color:var(--muted);font-size:13.5px}
input{width:100%;box-sizing:border-box;padding:9px 10px;border:1px solid var(--line);border-radius:6px;
background:transparent;color:inherit;font:13px ui-monospace,Menlo,monospace}
button{margin-top:12px;padding:8px 14px;border:0;border-radius:6px;background:#2f6f4f;color:#fff;font:inherit;cursor:pointer}
.err{color:#c0392b;font-size:13px;margin-top:10px}
</style></head><body>
<form method=post action="/login">
<h1>Marshal</h1>
<p>Paste the access token. Run <code>marshal token</code> on the Marshal host to see it.</p>
<input name=token type=password autocomplete=current-password autofocus required>
<input name=next type=hidden value="__NEXT__">
<button type=submit>Sign in</button>
__ERR__
</form></body></html>"""


def _login_html(next_path: str, error: bool = False) -> bytes:
    page = LOGIN_PAGE.replace("__NEXT__", html.escape(next_path, quote=True)).replace(
        "__ERR__", '<div class="err">That token is not right.</div>' if error else ""
    )
    return page.encode("utf-8")


def _safe_next(value: str) -> str:
    # Only same-site relative paths; never "//host" or "http://…".
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value


def _cookie_header(token: str, secure: bool) -> bytes:
    attrs = f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"
    if secure:
        attrs += "; Secure"
    return attrs.encode("latin-1")


CF_ACCESS_HEADER = b"cf-access-jwt-assertion"


class CloudflareAccessVerifier:
    """Checks the signed pass Cloudflare Access adds to requests it let through.

    Behind Cloudflare Access, a signed-in browser's requests reach Marshal with a
    ``Cf-Access-Jwt-Assertion`` header: a JWT signed by your team's Access keys.
    Verifying its signature, audience (the Access application's AUD tag), issuer and
    expiry proves Cloudflare already authenticated the person, so Marshal doesn't
    ask again. A forged or copied header fails the signature or audience check.
    """

    def __init__(
        self,
        team_domain: str,
        audience: str,
        allowed_emails: set[str] | None = None,
        jwks_client: Any = None,
    ):
        import jwt

        domain = team_domain.strip().removeprefix("https://").rstrip("/")
        self.issuer = f"https://{domain}"
        self.audience = audience.strip()
        self.allowed_emails = {e.strip().lower() for e in (allowed_emails or set()) if e.strip()}
        self._jwt = jwt
        self._jwks = jwks_client or jwt.PyJWKClient(
            f"{self.issuer}/cdn-cgi/access/certs", cache_keys=True, lifespan=3600
        )

    def verify(self, assertion: str) -> dict[str, Any] | None:
        """Claims when the assertion is genuine and allowed, else None. Never raises."""
        try:
            key = self._jwks.get_signing_key_from_jwt(assertion).key
            claims = self._jwt.decode(
                assertion,
                key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "iat", "aud", "iss"]},
            )
        except Exception:
            return None
        if self.allowed_emails and str(claims.get("email") or "").lower() not in self.allowed_emails:
            return None
        return claims


def _cf_assertion(headers: list[tuple[bytes, bytes]]) -> str | None:
    for k, v in headers:
        if k.lower() == CF_ACCESS_HEADER:
            return v.decode("latin-1").strip() or None
    return None


class TokenAuthMiddleware:
    """ASGI middleware: every HTTP request needs the token (header or cookie), or a
    valid Cloudflare Access pass when ``cf_access`` is configured."""

    def __init__(self, app: Any, token: str, cf_access: CloudflareAccessVerifier | None = None):
        self.app = app
        self.token = token
        self.cf_access = cf_access

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = scope.get("headers") or []
        path = scope.get("path") or "/"
        secure = scope.get("scheme") == "https"

        if path == "/login":
            await self._login(scope, receive, send, secure)
            return

        if any(_ok(t, self.token) for t in _header_tokens(headers)) or _ok(
            _cookie_value(headers), self.token
        ):
            await self.app(scope, receive, send)
            return

        # Signed in through Cloudflare Access (browser behind the tunnel): no second login.
        if self.cf_access is not None:
            assertion = _cf_assertion(headers)
            if assertion:
                import anyio

                if await anyio.to_thread.run_sync(self.cf_access.verify, assertion):
                    await self.app(scope, receive, send)
                    return

        # ?token=… sign-in link: set the cookie, then redirect without the token in the URL.
        qs = parse_qsl((scope.get("query_string") or b"").decode("latin-1"), keep_blank_values=True)
        given = next((v for k, v in qs if k == "token"), None)
        if scope.get("method") == "GET" and _ok(given, self.token):
            rest = urlencode([(k, v) for k, v in qs if k != "token"])
            await self._redirect(send, path + (f"?{rest}" if rest else ""), secure=secure)
            return

        if _wants_html(scope):
            raw_qs = (scope.get("query_string") or b"").decode("latin-1")
            await self._send(send, 401, _login_html(path + (f"?{raw_qs}" if raw_qs else "")),
                             b"text/html; charset=utf-8")
            return
        await self._send(
            send, 401,
            b'{"detail":"Marshal access token required (Authorization: Bearer <token>). Run `marshal token` on the host."}',
            b"application/json",
            extra=[(b"www-authenticate", b'Bearer realm="marshal"')],
        )

    async def _login(self, scope: dict[str, Any], receive: Any, send: Any, secure: bool) -> None:
        if scope.get("method") != "POST":
            qs = dict(parse_qsl((scope.get("query_string") or b"").decode("latin-1")))
            await self._send(send, 200, _login_html(_safe_next(qs.get("next", "/"))),
                             b"text/html; charset=utf-8")
            return
        body = b""
        while True:
            msg = await receive()
            body += msg.get("body", b"")
            if len(body) > 16_384:
                break
            if not msg.get("more_body"):
                break
        form = dict(parse_qsl(body.decode("utf-8", "replace")))
        nxt = _safe_next(form.get("next") or "/")
        if _ok((form.get("token") or "").strip(), self.token):
            await self._redirect(send, nxt, secure=secure)
        else:
            await self._send(send, 401, _login_html(nxt, error=True), b"text/html; charset=utf-8")

    async def _redirect(self, send: Any, location: str, *, secure: bool) -> None:
        await send({
            "type": "http.response.start",
            "status": 303,
            "headers": [
                (b"location", _safe_next(location).encode("latin-1", "replace")),
                (b"set-cookie", _cookie_header(self.token, secure)),
                (b"cache-control", b"no-store"),
                (b"content-length", b"0"),
            ],
        })
        await send({"type": "http.response.body", "body": b""})

    @staticmethod
    async def _send(send: Any, status: int, body: bytes, ctype: bytes,
                    extra: list[tuple[bytes, bytes]] | None = None) -> None:
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", ctype),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
                *(extra or []),
            ],
        })
        await send({"type": "http.response.body", "body": body})
