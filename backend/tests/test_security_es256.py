"""ES256 / JWKS verification: the JWKS URL must come from settings, never
from the token's own (unverified) `iss` claim."""
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from jwt import PyJWKClient
from jwt.algorithms import ECAlgorithm

from app.core import security
from app.core.security import InvalidTokenError, verify_supabase_jwt

JWT_SECRET = "test-secret-key-padded-for-tests"
SUPABASE_URL = "http://test:54321"  # matches conftest's SUPABASE_URL
EXPECTED_ISS = f"{SUPABASE_URL}/auth/v1"
EXPECTED_JWKS_URL = f"{EXPECTED_ISS}/.well-known/jwks.json"
ATTACKER_ISS = "https://attacker.example/auth/v1"


def _keypair(kid: str):
    priv = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(priv.public_key()))
    jwk.update({"kid": kid, "alg": "ES256", "use": "sig"})
    return priv, {"keys": [jwk]}


def _es256_token(priv, kid: str, iss: str, sub: str = "user-es") -> str:
    now = int(time.time())
    payload = {
        "sub": sub,
        "iss": iss,
        "aud": "authenticated",
        "iat": now,
        "exp": now + 3600,
    }
    return jwt.encode(payload, priv, algorithm="ES256", headers={"kid": kid})


@pytest.fixture
def jwks(monkeypatch):
    """Fake network: map JWKS URL -> JWKS document; record every fetch."""
    served: dict[str, dict] = {}
    fetched: list[str] = []

    def fake_fetch(self: PyJWKClient):
        fetched.append(self.uri)
        if self.uri not in served:
            raise jwt.PyJWKClientError(f"no JWKS at {self.uri}")
        return served[self.uri]

    monkeypatch.setattr(PyJWKClient, "fetch_data", fake_fetch)
    monkeypatch.setattr(security, "_jwks_clients", {})
    return served, fetched


def test_forged_token_with_attacker_iss_is_rejected(jwks):
    served, fetched = jwks
    # Attacker signs with their own key and hosts the matching JWKS.
    priv, doc = _keypair("evil")
    served[f"{ATTACKER_ISS}/.well-known/jwks.json"] = doc
    token = _es256_token(priv, "evil", ATTACKER_ISS)

    with pytest.raises(InvalidTokenError):
        verify_supabase_jwt(token, JWT_SECRET)
    assert not any("attacker.example" in u for u in fetched)


def test_attacker_key_with_expected_iss_is_rejected(jwks):
    # Even claiming the right iss doesn't help: the key isn't in our JWKS.
    served, _ = jwks
    _, real_doc = _keypair("real")
    served[EXPECTED_JWKS_URL] = real_doc
    evil_priv, _ = _keypair("real")  # same kid, different key
    token = _es256_token(evil_priv, "real", EXPECTED_ISS)

    with pytest.raises(InvalidTokenError):
        verify_supabase_jwt(token, JWT_SECRET)


def test_valid_es256_token_is_accepted(jwks):
    served, fetched = jwks
    priv, doc = _keypair("real")
    served[EXPECTED_JWKS_URL] = doc
    token = _es256_token(priv, "real", EXPECTED_ISS, sub="user-good")

    assert verify_supabase_jwt(token, JWT_SECRET) == "user-good"
    assert fetched == [EXPECTED_JWKS_URL]


def test_es256_token_with_wrong_iss_signed_by_real_key_is_rejected(jwks):
    # Signature valid, but iss isn't our Supabase issuer.
    served, _ = jwks
    priv, doc = _keypair("real")
    served[EXPECTED_JWKS_URL] = doc
    token = _es256_token(priv, "real", "https://other-project.supabase.co/auth/v1")

    with pytest.raises(InvalidTokenError):
        verify_supabase_jwt(token, JWT_SECRET)


def test_jwks_client_is_cached_once_regardless_of_token_iss(jwks):
    served, fetched = jwks
    priv, doc = _keypair("real")
    served[EXPECTED_JWKS_URL] = doc
    for i in range(3):
        verify_supabase_jwt(_es256_token(priv, "real", EXPECTED_ISS), JWT_SECRET)
    for i in range(3):
        with pytest.raises(InvalidTokenError):
            verify_supabase_jwt(
                _es256_token(priv, "real", f"https://a{i}.example/auth/v1"),
                JWT_SECRET,
            )

    assert list(security._jwks_clients) == [EXPECTED_JWKS_URL]
    assert fetched == [EXPECTED_JWKS_URL]  # keys cached, one fetch total
