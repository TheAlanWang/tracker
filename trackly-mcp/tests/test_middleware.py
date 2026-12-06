"""ASGI auth middleware: verify HS256 Supabase tokens, set contextvars, return 401 on fail."""

import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from jwt import PyJWKClient
from jwt.algorithms import ECAlgorithm
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from trackly_mcp.context import get_bearer, get_user_id
from trackly_mcp.middleware import AuthMiddleware

SECRET = "test-secret-32-bytes-for-hs256-yes"
SUPABASE_URL = "http://supabase.test"


def _mint(sub: str = "u-1", aud: str = "authenticated", expires_in: int = 60) -> str:
    now = int(time.time())
    return jwt.encode(
        {"sub": sub, "aud": aud, "iat": now, "exp": now + expires_in},
        SECRET,
        algorithm="HS256",
    )


async def _whoami(request: Request) -> JSONResponse:
    return JSONResponse({"sub": get_user_id(), "bearer": get_bearer()})


@pytest.fixture
def app():
    app = Starlette(routes=[Route("/mcp", _whoami, methods=["GET"])])
    app.add_middleware(
        AuthMiddleware,
        jwt_secret=SECRET,
        supabase_url=SUPABASE_URL,
        protected_prefix="/mcp",
        resource_metadata_url="https://mcp.test/.well-known/oauth-protected-resource",
    )
    return app


async def test_valid_token_passes_through(app):
    transport = httpx.ASGITransport(app=app)
    tok = _mint(sub="user-A")
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/mcp", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200
    assert r.json() == {"sub": "user-A", "bearer": tok}


async def test_missing_authorization_returns_401(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/mcp")
    assert r.status_code == 401
    assert "Bearer" in r.headers["WWW-Authenticate"]
    assert "resource_metadata" in r.headers["WWW-Authenticate"]


async def test_malformed_authorization_returns_401(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/mcp", headers={"Authorization": "NotBearer foo"})
    assert r.status_code == 401


async def test_invalid_signature_returns_401(app):
    transport = httpx.ASGITransport(app=app)
    bad = jwt.encode(
        {"sub": "u", "aud": "authenticated", "exp": int(time.time()) + 60},
        "wrong-secret-padded-32-bytes-for-hs",
        algorithm="HS256",
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/mcp", headers={"Authorization": f"Bearer {bad}"})
    assert r.status_code == 401


async def test_expired_token_returns_401(app):
    transport = httpx.ASGITransport(app=app)
    tok = _mint(expires_in=-1)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/mcp", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 401


async def test_wrong_audience_returns_401(app):
    transport = httpx.ASGITransport(app=app)
    tok = _mint(aud="service_role")  # not "authenticated"
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/mcp", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 401


async def test_unprotected_path_does_not_check_auth(app):
    """Only /mcp* is protected; OAuth endpoints (/authorize etc.) are not."""
    @app.router.routes.append  # type: ignore[arg-type]
    async def _():
        pass
    # Re-mount a simple unprotected route
    app.router.routes.insert(0, Route("/authorize", lambda r: JSONResponse({}), methods=["GET"]))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/authorize")
    assert r.status_code == 200


# ---- ES256 / JWKS: issuer + JWKS URL must come from config, not the token ----

EXPECTED_ISS = f"{SUPABASE_URL}/auth/v1"
EXPECTED_JWKS_URL = f"{EXPECTED_ISS}/.well-known/jwks.json"
ATTACKER_ISS = "https://attacker.example/auth/v1"


def _keypair(kid: str):
    priv = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(priv.public_key()))
    jwk.update({"kid": kid, "alg": "ES256", "use": "sig"})
    return priv, {"keys": [jwk]}


def _mint_es256(priv, kid: str, iss: str, sub: str = "u-es") -> str:
    now = int(time.time())
    return jwt.encode(
        {"sub": sub, "iss": iss, "aud": "authenticated", "iat": now, "exp": now + 60},
        priv,
        algorithm="ES256",
        headers={"kid": kid},
    )


@pytest.fixture
def jwks(monkeypatch):
    """Fake network: JWKS URL -> document; records every fetch. No real hosts."""
    served: dict[str, dict] = {}
    fetched: list[str] = []

    def fake_fetch(self: PyJWKClient):
        fetched.append(self.uri)
        if self.uri not in served:
            raise jwt.PyJWKClientError(f"no JWKS at {self.uri}")
        return served[self.uri]

    monkeypatch.setattr(PyJWKClient, "fetch_data", fake_fetch)
    return served, fetched


async def _get(app, tok: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.get("/mcp", headers={"Authorization": f"Bearer {tok}"})


async def test_es256_forged_attacker_iss_rejected_without_fetch(app, jwks):
    served, fetched = jwks
    priv, doc = _keypair("evil")
    served[f"{ATTACKER_ISS}/.well-known/jwks.json"] = doc
    r = await _get(app, _mint_es256(priv, "evil", ATTACKER_ISS))
    assert r.status_code == 401
    assert not any("attacker.example" in u for u in fetched)


async def test_es256_attacker_key_with_expected_iss_rejected(app, jwks):
    served, _ = jwks
    _, real_doc = _keypair("real")
    served[EXPECTED_JWKS_URL] = real_doc
    evil_priv, _ = _keypair("real")  # same kid, different key
    r = await _get(app, _mint_es256(evil_priv, "real", EXPECTED_ISS))
    assert r.status_code == 401


async def test_es256_real_key_wrong_iss_rejected(app, jwks):
    served, _ = jwks
    priv, doc = _keypair("real")
    served[EXPECTED_JWKS_URL] = doc
    r = await _get(app, _mint_es256(priv, "real", "https://other.supabase.co/auth/v1"))
    assert r.status_code == 401


async def test_es256_valid_token_passes_and_jwks_fetched_once(app, jwks):
    served, fetched = jwks
    priv, doc = _keypair("real")
    served[EXPECTED_JWKS_URL] = doc
    for _ in range(3):
        tok = _mint_es256(priv, "real", EXPECTED_ISS, sub="user-ES")
        r = await _get(app, tok)
        assert r.status_code == 200
        assert r.json()["sub"] == "user-ES"
    assert fetched == [EXPECTED_JWKS_URL]
