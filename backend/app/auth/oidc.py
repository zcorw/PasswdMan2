from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from authlib.common.urls import add_params_to_uri
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from fastapi import Request, Response
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet
from joserfc.jwt import JWTClaimsRegistry
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session as DbSession

from app.audit.service import record_audit_event
from app.auth.dependencies import active_session_from_cookie
from app.auth.models import OidcAuthState, User, UserOidcIdentity
from app.auth.security import hash_password, hash_session_token, normalize_utc, utc_now
from app.auth.service import (
    create_user_session,
    get_user_oidc_identity,
    set_session_cookie,
    user_has_vault,
)
from app.settings import Settings


logger = logging.getLogger("passwdman2.oidc")

OIDC_TX_COOKIE_NAME = "passwdman2_oidc_tx"
OIDC_TX_COOKIE_PATH = "/api/auth/oidc"
OIDC_STATE_TTL = timedelta(minutes=10)
OIDC_CACHE_TTL_SECONDS = 300.0
ALLOWED_ID_TOKEN_ALGS = ["RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "EdDSA"]

_discovery_cache: dict[str, tuple[float, "OidcProviderMetadata"]] = {}
_jwks_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_http_transport_override: httpx.BaseTransport | None = None


@dataclass(frozen=True)
class OidcProviderMetadata:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str


class OidcFlowError(Exception):
    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


def clear_oidc_caches() -> None:
    _discovery_cache.clear()
    _jwks_cache.clear()


def set_http_transport_override(transport: httpx.BaseTransport | None) -> None:
    global _http_transport_override
    _http_transport_override = transport


def _build_http_client(settings: Settings) -> httpx.Client:
    kwargs: dict[str, Any] = {
        "timeout": settings.oidc_timeout_seconds,
        "follow_redirects": False,
    }
    if _http_transport_override is not None:
        kwargs["transport"] = _http_transport_override
    return httpx.Client(**kwargs)


def normalize_issuer(issuer: str) -> str:
    return issuer.strip().rstrip("/")


def sanitize_return_to(raw: str | None, default: str = "/vault") -> str:
    if not raw or not isinstance(raw, str):
        return default
    candidate = raw.strip()
    if (
        not candidate
        or len(candidate) > 512
        or any(ch in candidate for ch in ("\r", "\n", "\x00", "\\"))
        or not candidate.startswith("/")
        or candidate.startswith("//")
    ):
        return default
    parsed = urlsplit(candidate)
    if parsed.scheme or parsed.netloc:
        return default
    if parsed.path in ("/login", "/register"):
        return default
    return candidate


def _append_query_param(path: str, key: str, value: str) -> str:
    parsed = urlsplit(path)
    existing = f"{parsed.query}&" if parsed.query else ""
    new_query = f"{existing}{urlencode({key: value})}"
    return urlunsplit(("", "", parsed.path, new_query, parsed.fragment))


def _validate_endpoint_url(url: Any, *, settings: Settings) -> str:
    if not isinstance(url, str) or not url.strip():
        raise OidcFlowError("provider_unavailable")
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    allowed = ("https",) if settings.is_production else ("http", "https")
    if parsed.scheme not in allowed or not parsed.netloc:
        raise OidcFlowError("provider_unavailable")
    return cleaned


def fetch_discovery_metadata(
    settings: Settings, *, force_refresh: bool = False
) -> OidcProviderMetadata:
    issuer = normalize_issuer(settings.oidc_issuer)
    now_mono = time.monotonic()
    cached = _discovery_cache.get(issuer)
    if not force_refresh and cached is not None and cached[0] > now_mono:
        return cached[1]

    discovery_url = f"{issuer}/.well-known/openid-configuration"
    try:
        with _build_http_client(settings) as client:
            resp = client.get(discovery_url, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise OidcFlowError("provider_unavailable") from exc

    if resp.status_code != 200:
        raise OidcFlowError("provider_unavailable")
    try:
        data = resp.json()
    except ValueError as exc:
        raise OidcFlowError("provider_unavailable") from exc

    discovered_issuer = normalize_issuer(str(data.get("issuer", "")))
    if not discovered_issuer or discovered_issuer != issuer:
        raise OidcFlowError("provider_unavailable")

    metadata = OidcProviderMetadata(
        issuer=issuer,
        authorization_endpoint=_validate_endpoint_url(
            data.get("authorization_endpoint"), settings=settings
        ),
        token_endpoint=_validate_endpoint_url(data.get("token_endpoint"), settings=settings),
        jwks_uri=_validate_endpoint_url(data.get("jwks_uri"), settings=settings),
    )
    _discovery_cache[issuer] = (now_mono + OIDC_CACHE_TTL_SECONDS, metadata)
    return metadata


def fetch_jwks(
    settings: Settings, jwks_uri: str, *, force_refresh: bool = False
) -> dict[str, Any]:
    now_mono = time.monotonic()
    cached = _jwks_cache.get(jwks_uri)
    if not force_refresh and cached is not None and cached[0] > now_mono:
        return cached[1]

    try:
        with _build_http_client(settings) as client:
            resp = client.get(jwks_uri, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise OidcFlowError("provider_unavailable") from exc

    if resp.status_code != 200:
        raise OidcFlowError("provider_unavailable")
    try:
        data = resp.json()
    except ValueError as exc:
        raise OidcFlowError("provider_unavailable") from exc

    if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
        raise OidcFlowError("provider_unavailable")

    _jwks_cache[jwks_uri] = (now_mono + OIDC_CACHE_TTL_SECONDS, data)
    return data


def _extract_unverified_header(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        raise OidcFlowError("callback_failed")
    header_b64 = parts[0]
    padded = header_b64 + "=" * (-len(header_b64) % 4)
    try:
        header_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        header = json.loads(header_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise OidcFlowError("callback_failed") from exc
    if not isinstance(header, dict):
        raise OidcFlowError("callback_failed")
    return header


def _verify_id_token(
    id_token: str,
    *,
    settings: Settings,
    metadata: OidcProviderMetadata,
    expected_nonce: str,
    now: datetime,
) -> dict[str, Any]:
    header = _extract_unverified_header(id_token)
    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in ALLOWED_ID_TOKEN_ALGS:
        raise OidcFlowError("callback_failed")

    kid = header.get("kid")
    jwks_data = fetch_jwks(settings, metadata.jwks_uri, force_refresh=False)
    if isinstance(kid, str) and not any(k.get("kid") == kid for k in jwks_data.get("keys", [])):
        jwks_data = fetch_jwks(settings, metadata.jwks_uri, force_refresh=True)

    try:
        key_set = KeySet.import_key_set(jwks_data)
        decoded = jwt.decode(id_token, key_set, algorithms=ALLOWED_ID_TOKEN_ALGS)
        registry = JWTClaimsRegistry(
            now=int(now.timestamp()),
            leeway=60,
            iss={"essential": True},
            sub={"essential": True},
            aud={"essential": True},
            exp={"essential": True},
            nonce={"essential": True},
        )
        registry.validate(decoded.claims)
        claims = decoded.claims
    except (JoseError, ValueError, TypeError) as exc:
        raise OidcFlowError("callback_failed") from exc

    claim_iss = normalize_issuer(str(claims.get("iss", "")))
    if claim_iss != metadata.issuer:
        raise OidcFlowError("callback_failed")

    claim_aud = claims.get("aud")
    if isinstance(claim_aud, str):
        if claim_aud != settings.oidc_client_id:
            raise OidcFlowError("callback_failed")
    elif isinstance(claim_aud, list):
        if settings.oidc_client_id not in claim_aud:
            raise OidcFlowError("callback_failed")
        if len(claim_aud) > 1 and claims.get("azp") != settings.oidc_client_id:
            raise OidcFlowError("callback_failed")
    else:
        raise OidcFlowError("callback_failed")

    claim_nonce = claims.get("nonce")
    if not isinstance(claim_nonce, str) or not hmac.compare_digest(claim_nonce, expected_nonce):
        raise OidcFlowError("callback_failed")

    claim_sub = claims.get("sub")
    if not isinstance(claim_sub, str) or not claim_sub.strip() or len(claim_sub) > 255:
        raise OidcFlowError("callback_failed")

    return dict(claims)


def _exchange_authorization_code(
    *,
    settings: Settings,
    token_endpoint: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
) -> str:
    form_data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": settings.oidc_client_id,
        "client_secret": settings.oidc_client_secret.get_secret_value(),
        "code_verifier": code_verifier,
    }
    try:
        with _build_http_client(settings) as client:
            resp = client.post(
                token_endpoint,
                data=form_data,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        raise OidcFlowError("provider_unavailable") from exc

    if resp.status_code >= 500:
        raise OidcFlowError("provider_unavailable")
    if resp.status_code != 200:
        raise OidcFlowError("callback_failed")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise OidcFlowError("callback_failed") from exc

    id_token = payload.get("id_token")
    if not isinstance(id_token, str) or not id_token.strip():
        raise OidcFlowError("callback_failed")
    return id_token


def set_oidc_tx_cookie(response: Response, tx_token: str, settings: Settings) -> None:
    response.set_cookie(
        key=OIDC_TX_COOKIE_NAME,
        value=tx_token,
        max_age=int(OIDC_STATE_TTL.total_seconds()),
        httponly=True,
        secure=settings.session_cookie_secure or settings.is_production,
        samesite="lax",
        path=OIDC_TX_COOKIE_PATH,
    )


def clear_oidc_tx_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        OIDC_TX_COOKIE_NAME,
        path=OIDC_TX_COOKIE_PATH,
        httponly=True,
        secure=settings.session_cookie_secure or settings.is_production,
        samesite="lax",
    )


def start_oidc_flow(
    db: DbSession,
    settings: Settings,
    response: Response,
    *,
    intent: str,
    return_to: str | None,
    bind_user_id: str | None = None,
) -> str:
    metadata = fetch_discovery_metadata(settings)

    now = utc_now()
    db.execute(delete(OidcAuthState).where(OidcAuthState.expires_at <= now))

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    tx_token = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    default_target = "/settings" if intent == "bind" else "/vault"
    safe_return_to = sanitize_return_to(return_to, default=default_target)

    db.add(
        OidcAuthState(
            state_hash=hash_session_token(state),
            tx_hash=hash_session_token(tx_token),
            nonce=nonce,
            code_verifier=code_verifier,
            redirect_uri=settings.oidc_redirect_uri,
            return_to=safe_return_to,
            intent=intent,
            bind_user_id=bind_user_id,
            expires_at=now + OIDC_STATE_TTL,
            created_at=now,
        )
    )
    db.commit()

    set_oidc_tx_cookie(response, tx_token, settings)
    params = [
        ("response_type", "code"),
        ("client_id", settings.oidc_client_id),
        ("redirect_uri", settings.oidc_redirect_uri),
        ("scope", settings.oidc_scopes),
        ("state", state),
        ("nonce", nonce),
        ("code_challenge", create_s256_code_challenge(code_verifier)),
        ("code_challenge_method", "S256"),
    ]
    return add_params_to_uri(metadata.authorization_endpoint, params)


def _record_oidc_failure(
    db: DbSession,
    request: Request,
    *,
    reason: str,
    user_id: str | None = None,
    action: str = "auth.oidc_failed",
) -> None:
    logger.warning("OIDC flow rejected: action=%s reason=%s", action, reason)
    if user_id is not None:
        record_audit_event(
            db,
            request,
            user_id=user_id,
            action=action,
            resource_type="oidc",
            metadata={"reason": reason},
        )
        db.commit()


def _error_redirect_url(intent: str, error_code: str) -> str:
    base_path = "/settings" if intent == "bind" else "/login"
    return _append_query_param(base_path, "oidcError", error_code)


def _provision_authorized_user(
    db: DbSession,
    *,
    issuer: str,
    subject: str,
    claims: dict[str, Any],
    now: datetime,
) -> User | None:
    raw_email = claims.get("email")
    if isinstance(raw_email, str) and "@" in raw_email.strip() and len(raw_email.strip()) <= 320:
        candidate_email = raw_email.strip().lower()
        existing_by_email = db.scalar(select(User).where(User.email == candidate_email))
        if existing_by_email is not None:
            # Never auto-link to an existing user by email.
            return None
        email = candidate_email
    else:
        sub_digest = hashlib.sha256(f"{issuer}\n{subject}".encode("utf-8")).hexdigest()[:24]
        email = f"oidc-{sub_digest}@oidc.local"

    user = User(
        email=email,
        password_hash=hash_password(secrets.token_urlsafe(48)),
        status="active",
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    db.flush()
    db.add(
        UserOidcIdentity(
            user_id=user.id,
            issuer=issuer,
            subject=subject,
            created_at=now,
            updated_at=now,
        )
    )
    db.flush()
    return user


def complete_oidc_callback(
    db: DbSession,
    settings: Settings,
    request: Request,
    response: Response,
    *,
    code: str | None,
    state: str | None,
    error: str | None,
) -> str:
    clear_oidc_tx_cookie(response, settings)
    now = utc_now()

    if not settings.oidc_enabled:
        return _error_redirect_url("login", "oidc_disabled")

    state_hash = hash_session_token(state) if state else None
    auth_state = (
        db.scalar(select(OidcAuthState).where(OidcAuthState.state_hash == state_hash))
        if state_hash
        else None
    )
    intent = auth_state.intent if auth_state else "login"

    if error:
        mapped = "access_denied" if error == "access_denied" else "callback_failed"
        _record_oidc_failure(
            db,
            request,
            reason=mapped,
            user_id=auth_state.bind_user_id if auth_state else None,
        )
        return _error_redirect_url(intent, mapped)

    tx_token = request.cookies.get(OIDC_TX_COOKIE_NAME)
    if not code or not state or not tx_token or auth_state is None:
        _record_oidc_failure(db, request, reason="invalid_state")
        return _error_redirect_url(intent, "invalid_state")

    tx_hash = hash_session_token(tx_token)
    if normalize_utc(auth_state.expires_at) <= now:
        _record_oidc_failure(
            db,
            request,
            reason="invalid_state",
            user_id=auth_state.bind_user_id,
        )
        return _error_redirect_url(intent, "invalid_state")

    consumed = db.execute(
        update(OidcAuthState)
        .where(
            OidcAuthState.id == auth_state.id,
            OidcAuthState.tx_hash == tx_hash,
            OidcAuthState.used_at.is_(None),
        )
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    )
    if consumed.rowcount != 1:
        db.rollback()
        _record_oidc_failure(
            db,
            request,
            reason="invalid_state",
            user_id=auth_state.bind_user_id,
        )
        return _error_redirect_url(intent, "invalid_state")
    db.commit()

    try:
        metadata = fetch_discovery_metadata(settings)
        id_token = _exchange_authorization_code(
            settings=settings,
            token_endpoint=metadata.token_endpoint,
            code=code,
            redirect_uri=auth_state.redirect_uri,
            code_verifier=auth_state.code_verifier,
        )
        claims = _verify_id_token(
            id_token,
            settings=settings,
            metadata=metadata,
            expected_nonce=auth_state.nonce,
            now=now,
        )
    except OidcFlowError as exc:
        _record_oidc_failure(
            db,
            request,
            reason=exc.error_code,
            user_id=auth_state.bind_user_id,
        )
        return _error_redirect_url(intent, exc.error_code)

    canonical_issuer = metadata.issuer
    subject = str(claims["sub"]).strip()

    if auth_state.intent == "bind":
        current_session = active_session_from_cookie(request, db, settings)
        if current_session is None or current_session.user_id != auth_state.bind_user_id:
            _record_oidc_failure(
                db,
                request,
                reason="invalid_state",
                user_id=auth_state.bind_user_id,
            )
            return _error_redirect_url("bind", "invalid_state")

        target_user = current_session.user
        if target_user.status != "active":
            _record_oidc_failure(
                db,
                request,
                reason="account_disabled",
                user_id=target_user.id,
            )
            return _error_redirect_url("login", "account_disabled")

        existing_owner = db.scalar(
            select(UserOidcIdentity).where(
                UserOidcIdentity.issuer == canonical_issuer,
                UserOidcIdentity.subject == subject,
            )
        )
        if existing_owner is not None and existing_owner.user_id != target_user.id:
            _record_oidc_failure(
                db,
                request,
                reason="already_bound",
                user_id=target_user.id,
                action="auth.oidc_bind_conflict",
            )
            return _error_redirect_url("bind", "already_bound")

        current_identity = get_user_oidc_identity(db, target_user.id)
        if current_identity is None:
            db.add(
                UserOidcIdentity(
                    user_id=target_user.id,
                    issuer=canonical_issuer,
                    subject=subject,
                    created_at=now,
                    updated_at=now,
                )
            )
        else:
            current_identity.issuer = canonical_issuer
            current_identity.subject = subject
            current_identity.updated_at = now

        record_audit_event(
            db,
            request,
            user_id=target_user.id,
            action="auth.oidc_bound",
            resource_type="user",
            resource_id=target_user.id,
            metadata={"issuer": canonical_issuer},
        )
        db.commit()
        return _append_query_param(
            sanitize_return_to(auth_state.return_to, default="/settings"),
            "oidcBound",
            "1",
        )

    matched_identity = db.scalar(
        select(UserOidcIdentity).where(
            UserOidcIdentity.issuer == canonical_issuer,
            UserOidcIdentity.subject == subject,
        )
    )
    matched_user = db.get(User, matched_identity.user_id) if matched_identity else None

    if matched_user is None and subject in settings.provision_subjects:
        matched_user = _provision_authorized_user(
            db,
            issuer=canonical_issuer,
            subject=subject,
            claims=claims,
            now=now,
        )
        if matched_user is not None:
            record_audit_event(
                db,
                request,
                user_id=matched_user.id,
                action="auth.oidc_provisioned",
                resource_type="user",
                resource_id=matched_user.id,
                metadata={"issuer": canonical_issuer},
            )

    if matched_user is None:
        _record_oidc_failure(db, request, reason="unmapped", action="auth.oidc_unmapped")
        return _error_redirect_url("login", "unmapped")

    if matched_user.status != "active":
        _record_oidc_failure(
            db,
            request,
            reason="account_disabled",
            user_id=matched_user.id,
            action="auth.oidc_denied",
        )
        return _error_redirect_url("login", "account_disabled")

    _, token, ttl_minutes = create_user_session(
        db,
        request,
        settings,
        matched_user,
        auth_method="oidc",
        audit_action="auth.oidc_login",
        audit_metadata={"issuer": canonical_issuer},
        rotate_existing=True,
    )
    db.commit()
    set_session_cookie(response, token, settings, ttl_minutes=ttl_minutes)

    if not user_has_vault(db, matched_user.id):
        return "/vault/init"
    return sanitize_return_to(auth_state.return_to, default="/vault")


def bind_oidc_identity_for_email(
    db: DbSession,
    *,
    email: str,
    issuer: str,
    subject: str,
) -> UserOidcIdentity:
    """Explicit admin helper to bind an existing local user to an OIDC (issuer, subject)."""
    canonical_issuer = normalize_issuer(issuer)
    cleaned_subject = subject.strip()
    if not canonical_issuer or not cleaned_subject:
        raise ValueError("issuer and subject are required")

    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None:
        raise ValueError("user not found")

    existing_owner = db.scalar(
        select(UserOidcIdentity).where(
            UserOidcIdentity.issuer == canonical_issuer,
            UserOidcIdentity.subject == cleaned_subject,
        )
    )
    if existing_owner is not None and existing_owner.user_id != user.id:
        raise ValueError("oidc identity is already bound to another user")

    now = utc_now()
    current = get_user_oidc_identity(db, user.id)
    if current is None:
        current = UserOidcIdentity(
            user_id=user.id,
            issuer=canonical_issuer,
            subject=cleaned_subject,
            created_at=now,
            updated_at=now,
        )
        db.add(current)
    else:
        current.issuer = canonical_issuer
        current.subject = cleaned_subject
        current.updated_at = now

    db.commit()
    db.refresh(current)
    return current
