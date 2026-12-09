"""Keycloak RS256 JWKS Bearer JWT verification for the Next.js Patient Portal API."""

from dataclasses import dataclass
import json
import time
from typing import Any, Dict, Optional, Tuple

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import httpx
import jwt
from jwt.algorithms import RSAAlgorithm

from . import config

_bearer = HTTPBearer(auto_error=False)
_jwks_cache: Dict[str, Any] = {"keys": [], "fetched_at": 0.0}
_jwks_override: Optional[Dict[str, Any]] = None
_JWKS_TTL_SECONDS = 300.0


@dataclass(frozen=True)
class KeycloakPatientIdentity:
    sub: str
    email: str
    first_name: str
    last_name: str
    full_name: str
    roles: Tuple[str, ...]
    email_verified: bool = True


def set_jwks_override(jwks: Optional[Dict[str, Any]]) -> None:
    """Allow unit/integration tests to inject an ephemeral RSA JWK set."""
    global _jwks_override
    _jwks_override = jwks


def _get_jwks(force_refresh: bool = False) -> Dict[str, Any]:
    if _jwks_override is not None:
        return _jwks_override

    now = time.time()
    if not force_refresh and _jwks_cache["keys"] and (now - _jwks_cache["fetched_at"]) < _JWKS_TTL_SECONDS:
        return _jwks_cache

    try:
        res = httpx.get(config.KEYCLOAK_JWKS_URL, timeout=5.0)
        res.raise_for_status()
        data = res.json()
        _jwks_cache["keys"] = data.get("keys", [])
        _jwks_cache["fetched_at"] = now
        return _jwks_cache
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Identity provider JWKS unavailable: {type(exc).__name__}",
        )


def _find_signing_key(token: str):
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed Bearer token.")

    if header.get("alg") != "RS256":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Only RS256 tokens are accepted.")

    kid = header.get("kid")
    for force in (False, True):
        jwks = _get_jwks(force_refresh=force)
        for jwk in jwks.get("keys", []):
            if not kid or jwk.get("kid") == kid:
                return RSAAlgorithm.from_jwk(json.dumps(jwk))
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Signing key not found.")


def verify_keycloak_patient(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> KeycloakPatientIdentity:
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Bearer token required.")

    token = credentials.credentials
    public_key = _find_signing_key(token)

    try:
        payload = jwt.decode(
            token,
            public_key,
            algorithms=["RS256"],
            issuer=config.KEYCLOAK_ISSUER,
            options={"verify_aud": False},
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Access token has expired.")
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=f"Invalid token: {exc}")

    aud = payload.get("aud")
    azp = payload.get("azp")
    aud_list = [aud] if isinstance(aud, str) else (aud if isinstance(aud, list) else [])
    if config.KEYCLOAK_AUDIENCE and config.KEYCLOAK_AUDIENCE not in aud_list and azp != config.KEYCLOAK_AUDIENCE:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token audience.")

    realm_roles = tuple(payload.get("realm_access", {}).get("roles", []) or [])
    if not any(r in ("patient", "super_admin") for r in realm_roles):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient role for Patient Portal.")

    email = (payload.get("email") or payload.get("preferred_username") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing email claim.")

    first_name = (payload.get("given_name") or "").strip()
    last_name = (payload.get("family_name") or "").strip()
    full_name = (payload.get("name") or f"{first_name} {last_name}".strip() or email.split("@")[0]).strip()
    if not first_name:
        first_name = full_name.split(" ")[0]

    return KeycloakPatientIdentity(
        sub=str(payload.get("sub") or ""),
        email=email,
        first_name=first_name,
        last_name=last_name,
        full_name=full_name,
        roles=realm_roles,
        email_verified=bool(payload.get("email_verified", True)),
    )

