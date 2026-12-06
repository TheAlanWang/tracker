import ssl
import time
from threading import Lock

import certifi
import jwt
from jwt import PyJWKClient, PyJWTError

from app.core.config import get_settings


class InvalidTokenError(Exception):
    """Raised when JWT verification fails for any reason."""


# JWKS clients are expensive to instantiate (each verifies its own TLS
# session to fetch the JWKS document) so we cache one per JWKS URL for the
# lifetime of the process. The URL comes only from settings, so in practice
# this holds a single client. PyJWKClient caches the fetched keys for
# `lifespan` seconds (600 = 10 minutes); reusing the same client means we
# pay the network round-trip about once per 10 minutes, not per request.
_jwks_clients: dict[str, PyJWKClient] = {}
_jwks_clients_lock = Lock()

# PyJWKClient fetches over urllib, which uses the interpreter's default CA
# store. uv-managed Pythons on macOS ship without one, so local runs against
# hosted Supabase (`make dev-prd`) failed every request with
# CERTIFICATE_VERIFY_FAILED. certifi's bundle is the same everywhere, so this
# is a no-op on the Linux prod image.
_JWKS_SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())


def _get_jwks_client(jwks_url: str) -> PyJWKClient:
    """Return a process-wide cached PyJWKClient for the given URL."""
    client = _jwks_clients.get(jwks_url)
    if client is not None:
        return client
    with _jwks_clients_lock:
        client = _jwks_clients.get(jwks_url)
        if client is None:
            client = PyJWKClient(
                jwks_url,
                cache_keys=True,
                lifespan=600,
                ssl_context=_JWKS_SSL_CONTEXT,
            )
            _jwks_clients[jwks_url] = client
        return client


def _get_header_alg(token: str) -> str:
    """Return the 'alg' field from the JWT header without verifying."""
    try:
        header = jwt.get_unverified_header(token)
        return header.get("alg", "HS256")
    except Exception:
        return "HS256"


def verify_and_decode_supabase_jwt(token: str, jwt_secret: str) -> dict:
    """Verify a Supabase-issued JWT and return its full payload.

    Supports both HS256 (legacy/test) and ES256 (Supabase local dev v2+).
    Raises InvalidTokenError on any verification failure.
    """
    alg = _get_header_alg(token)
    try:
        if alg == "ES256":
            # Supabase local dev v2+ issues ES256 tokens; verify against the
            # JWKS of OUR configured Supabase project. Never derive the URL
            # from the token: its claims are attacker-controlled until the
            # signature has been checked.
            issuer = get_settings().supabase_url.rstrip("/") + "/auth/v1"
            jwks_client = _get_jwks_client(issuer + "/.well-known/jwks.json")
            signing_key = jwks_client.get_signing_key_from_jwt(token)
            return jwt.decode(
                token,
                signing_key.key,
                algorithms=["ES256"],
                audience="authenticated",
                issuer=issuer,
            )
        else:
            return jwt.decode(
                token,
                jwt_secret,
                algorithms=["HS256"],
                audience="authenticated",
            )
    except PyJWTError as exc:
        # PyJWTError also covers PyJWKClientError (JWKS fetch / unknown kid),
        # so those become a 401 instead of an unhandled 500.
        raise InvalidTokenError(str(exc)) from exc


def mint_service_jwt_for_user(user_id: str, jwt_secret: str, ttl_seconds: int = 600) -> str:
    """Mint a short-lived service_role JWT that's also bound to a user.

    Used by the backend to call Supabase such that:
      - role=service_role → PostgREST bypasses RLS
      - sub=user_id       → triggers see auth.uid() = user_id (real actor)

    Signed with the same HS256 secret PostgREST verifies against.
    """
    now = int(time.time())
    payload = {
        "role": "service_role",
        "sub": user_id,
        "iat": now,
        "exp": now + ttl_seconds,
    }
    return jwt.encode(payload, jwt_secret, algorithm="HS256")


def verify_supabase_jwt(token: str, jwt_secret: str) -> str:
    """Verify a Supabase-issued JWT and return the user_id (sub claim).

    Raises InvalidTokenError on any failure: bad signature, expired,
    missing sub, malformed, wrong audience.
    """
    payload = verify_and_decode_supabase_jwt(token, jwt_secret)
    user_id = payload.get("sub")
    if not user_id:
        raise InvalidTokenError("token missing 'sub' claim")

    return user_id
