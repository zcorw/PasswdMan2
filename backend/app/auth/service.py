from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from app.audit.service import record_audit_event
from app.auth.models import Session, User, UserOidcIdentity
from app.auth.security import create_session_token, hash_session_token, normalize_utc, utc_now
from app.settings import Settings
from app.vault.models import Vault


def get_user_oidc_identity(db: DbSession, user_id: str) -> UserOidcIdentity | None:
    return db.scalar(select(UserOidcIdentity).where(UserOidcIdentity.user_id == user_id))


def user_has_vault(db: DbSession, user_id: str) -> bool:
    return db.scalar(select(Vault.id).where(Vault.user_id == user_id)) is not None


def user_data(user: User, db: DbSession | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": user.id,
        "email": user.email,
        "status": user.status,
        "createdAt": normalize_utc(user.created_at).isoformat().replace("+00:00", "Z"),
    }
    if db is not None:
        identity = get_user_oidc_identity(db, user.id)
        data["oidcBound"] = identity is not None
        data["oidcIssuer"] = identity.issuer if identity is not None else None
        data["hasVault"] = user_has_vault(db, user.id)
    return data


def session_data(session: Session) -> dict[str, Any]:
    return {
        "id": session.id,
        "ipAddress": session.ip_address,
        "userAgent": session.user_agent,
        "authMethod": session.auth_method,
        "createdAt": normalize_utc(session.created_at).isoformat().replace("+00:00", "Z"),
        "expiresAt": normalize_utc(session.expires_at).isoformat().replace("+00:00", "Z"),
    }


def set_session_cookie(
    response: Response,
    token: str,
    settings: Settings,
    *,
    ttl_minutes: int | None = None,
) -> None:
    effective_ttl = ttl_minutes if ttl_minutes is not None else settings.session_ttl_minutes
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=effective_ttl * 60,
        httponly=True,
        secure=settings.session_cookie_secure or settings.is_production,
        samesite=settings.session_cookie_samesite,
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        settings.session_cookie_name,
        path="/",
        secure=settings.session_cookie_secure or settings.is_production,
        samesite=settings.session_cookie_samesite,
        httponly=True,
    )


def revoke_cookie_session(request: Request, db: DbSession, settings: Settings) -> None:
    raw_token = request.cookies.get(settings.session_cookie_name)
    if not raw_token:
        return
    existing = db.scalar(
        select(Session)
        .where(Session.token_hash == hash_session_token(raw_token))
        .where(Session.status == "active")
    )
    if existing is not None:
        existing.status = "revoked"
        existing.revoked_at = utc_now()


def create_user_session(
    db: DbSession,
    request: Request,
    settings: Settings,
    user: User,
    *,
    auth_method: str = "password",
    audit_action: str = "auth.login",
    audit_metadata: dict[str, Any] | None = None,
    rotate_existing: bool = True,
) -> tuple[Session, str, int]:
    now = utc_now()
    if rotate_existing:
        revoke_cookie_session(request, db, settings)

    ttl_minutes = settings.oidc_session_ttl_minutes if auth_method == "oidc" else settings.session_ttl_minutes
    token = create_session_token()
    session = Session(
        user_id=user.id,
        token_hash=hash_session_token(token),
        status="active",
        auth_method=auth_method,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        expires_at=now + timedelta(minutes=ttl_minutes),
        created_at=now,
    )
    db.add(session)
    db.flush()
    record_audit_event(
        db,
        request,
        user_id=user.id,
        action=audit_action,
        resource_type="session",
        resource_id=session.id,
        metadata=audit_metadata,
    )
    return session, token, ttl_minutes
