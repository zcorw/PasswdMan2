from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from app.audit.service import record_audit_event
from app.auth.dependencies import active_session_from_cookie
from app.auth.models import Session, User
from app.auth.oidc import (
    OidcFlowError,
    complete_oidc_callback,
    start_oidc_flow,
)
from app.auth.schemas import OidcBindStartPayload, validate_login_payload, validate_register_payload
from app.auth.security import (
    hash_password,
    normalize_utc,
    utc_now,
    verify_password,
)
from app.auth.service import (
    clear_session_cookie,
    create_user_session,
    get_user_oidc_identity,
    session_data,
    set_session_cookie,
    user_data,
)
from app.crypto.transport import CryptoEnvelopeError, get_nonce_store, get_server_key_provider
from app.db import get_db
from app.responses import error_response, ok_response
from app.settings import Settings, get_settings
from app.vault.models import Vault


router = APIRouter(prefix="/api/auth", tags=["auth"])


def registration_vault_data(vault: Vault) -> dict[str, Any]:
    return {
        "id": vault.id,
        "name": vault.name,
        "encryptedVaultKey": vault.encrypted_vault_key,
        "revision": vault.revision,
    }


def decrypt_payload(request: Request, envelope: dict[str, Any], validator):
    try:
        decrypted = get_server_key_provider().decrypt_envelope(envelope, get_nonce_store())
        return validator(decrypted.payload)
    except CryptoEnvelopeError as exc:
        return error_response(request, exc.code, exc.message, 400)
    except ValueError:
        return error_response(request, "INVALID_AUTH_PAYLOAD", "Invalid email or password", 422)


@router.get("/config")
def auth_config(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> Response:
    response = ok_response(
        request,
        {
            "authMode": settings.auth_mode,
            "passwordLoginEnabled": settings.password_login_enabled,
            "registrationEnabled": settings.password_login_enabled,
            "oidcEnabled": settings.oidc_enabled,
            "oidcProviderName": settings.oidc_provider_name,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/oidc/login")
def oidc_login(
    request: Request,
    return_to: str | None = Query(default="/vault", alias="returnTo"),
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if not settings.oidc_enabled:
        return error_response(request, "OIDC_DISABLED", "OIDC single sign-on is not enabled", 403)

    redirect_response = RedirectResponse(url="/login", status_code=302)
    redirect_response.headers["Cache-Control"] = "no-store"
    try:
        authorization_url = start_oidc_flow(
            db,
            settings,
            redirect_response,
            intent="login",
            return_to=return_to,
        )
    except OidcFlowError:
        return error_response(
            request,
            "OIDC_PROVIDER_UNAVAILABLE",
            "Identity provider is currently unavailable",
            502,
        )

    redirect_response.headers["location"] = authorization_url
    return redirect_response


@router.get("/oidc/callback")
def oidc_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    redirect_response = RedirectResponse(url="/login", status_code=302)
    redirect_response.headers["Cache-Control"] = "no-store"
    target_url = complete_oidc_callback(
        db,
        settings,
        request,
        redirect_response,
        code=code,
        state=state,
        error=error,
    )
    redirect_response.headers["location"] = target_url
    return redirect_response


@router.post("/oidc/bind")
def oidc_bind_start(
    request: Request,
    payload: OidcBindStartPayload | None = None,
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if not settings.oidc_enabled:
        return error_response(request, "OIDC_DISABLED", "OIDC single sign-on is not enabled", 403)

    session = active_session_from_cookie(request, db, settings)
    if session is None:
        return error_response(request, "UNAUTHENTICATED", "Authentication required", 401)

    response = ok_response(request, {"authorizationUrl": ""})
    response.headers["Cache-Control"] = "no-store"
    try:
        authorization_url = start_oidc_flow(
            db,
            settings,
            response,
            intent="bind",
            return_to=payload.return_to if payload else "/settings",
            bind_user_id=session.user_id,
        )
    except OidcFlowError:
        return error_response(
            request,
            "OIDC_PROVIDER_UNAVAILABLE",
            "Identity provider is currently unavailable",
            502,
        )

    final_response = ok_response(request, {"authorizationUrl": authorization_url})
    final_response.headers["Cache-Control"] = "no-store"
    for key, value in response.raw_headers:
        if key.lower() == b"set-cookie":
            final_response.raw_headers.append((key, value))
    return final_response


@router.delete("/oidc/binding")
def oidc_unbind(
    request: Request,
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    session = active_session_from_cookie(request, db, settings)
    if session is None:
        return error_response(request, "UNAUTHENTICATED", "Authentication required", 401)

    if settings.auth_mode == "oidc":
        return error_response(
            request,
            "OIDC_UNBIND_FORBIDDEN",
            "Cannot unbind OIDC identity while password login is disabled",
            409,
        )

    identity = get_user_oidc_identity(db, session.user_id)
    if identity is not None:
        previous_issuer = identity.issuer
        db.delete(identity)
        record_audit_event(
            db,
            request,
            user_id=session.user_id,
            action="auth.oidc_unbound",
            resource_type="user",
            resource_id=session.user_id,
            metadata={"issuer": previous_issuer},
        )
        db.commit()

    return ok_response(request, {"user": user_data(session.user, db)})


@router.post("/register")
def register(
    request: Request,
    envelope: dict[str, Any],
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if not settings.password_login_enabled:
        return error_response(
            request,
            "REGISTRATION_DISABLED",
            "Local password registration is disabled; sign in with single sign-on",
            403,
        )

    auth_payload = decrypt_payload(request, envelope, validate_register_payload)
    if isinstance(auth_payload, Response):
        return auth_payload

    now = utc_now()
    user = User(
        email=auth_payload.email,
        password_hash=hash_password(auth_payload.password),
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    try:
        db.flush()
        vault = Vault(
            user_id=user.id,
            name="Personal Vault",
            encrypted_vault_key=auth_payload.encrypted_vault_key,
            encrypted_data="",
            revision=1,
            created_at=now,
            updated_at=now,
        )
        db.add(vault)
        db.commit()
    except IntegrityError:
        db.rollback()
        return error_response(request, "EMAIL_ALREADY_REGISTERED", "Email is already registered", 409)

    db.refresh(user)
    db.refresh(vault)
    return ok_response(
        request,
        {"user": user_data(user, db), "vault": registration_vault_data(vault)},
        status_code=201,
    )


@router.post("/login")
def login(
    request: Request,
    envelope: dict[str, Any],
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    if not settings.password_login_enabled:
        return error_response(
            request,
            "PASSWORD_AUTH_DISABLED",
            "Local password login is disabled; sign in with single sign-on",
            403,
        )

    auth_payload = decrypt_payload(request, envelope, validate_login_payload)
    if isinstance(auth_payload, Response):
        return auth_payload

    user = db.scalar(select(User).where(User.email == auth_payload.email))
    now = utc_now()
    generic_error = error_response(request, "INVALID_CREDENTIALS", "Invalid email or password", 401)
    if user is None or user.status != "active":
        return generic_error

    if user.locked_until and normalize_utc(user.locked_until) > now:
        return error_response(request, "LOGIN_LOCKED", "Too many failed login attempts", 429)

    if not verify_password(auth_payload.password, user.password_hash):
        user.failed_login_count += 1
        if user.failed_login_count >= settings.login_max_failures:
            user.locked_until = now + timedelta(minutes=settings.login_lockout_minutes)
        user.updated_at = now
        db.commit()
        return generic_error

    user.failed_login_count = 0
    user.locked_until = None
    user.updated_at = now

    session, token, ttl_minutes = create_user_session(
        db,
        request,
        settings,
        user,
        auth_method="password",
        audit_action="auth.login",
        rotate_existing=True,
    )
    db.commit()
    db.refresh(session)

    response = ok_response(
        request,
        {
            "user": user_data(user, db),
            "session": {
                "id": session.id,
                "expiresAt": normalize_utc(session.expires_at).isoformat().replace("+00:00", "Z"),
            },
        },
    )
    set_session_cookie(response, token, settings, ttl_minutes=ttl_minutes)
    return response


@router.post("/logout")
def logout(
    request: Request,
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    session = active_session_from_cookie(request, db, settings)
    if session is not None:
        session.status = "revoked"
        session.revoked_at = utc_now()
        record_audit_event(
            db,
            request,
            user_id=session.user_id,
            action="auth.logout",
            resource_type="session",
            resource_id=session.id,
        )
        db.commit()

    response = ok_response(request, {"loggedOut": True})
    clear_session_cookie(response, settings)
    return response


@router.get("/session")
def current_session(
    request: Request,
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    session = active_session_from_cookie(request, db, settings)
    if session is None:
        return error_response(request, "UNAUTHENTICATED", "Authentication required", 401)

    return ok_response(
        request,
        {
            "user": user_data(session.user, db),
            "session": {
                "id": session.id,
                "expiresAt": normalize_utc(session.expires_at).isoformat().replace("+00:00", "Z"),
            },
        },
    )


@router.get("/sessions")
def list_sessions(
    request: Request,
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    session = active_session_from_cookie(request, db, settings)
    if session is None:
        return error_response(request, "UNAUTHENTICATED", "Authentication required", 401)

    sessions = db.scalars(
        select(Session)
        .where(Session.user_id == session.user_id)
        .where(Session.status == "active")
        .order_by(Session.created_at.desc())
    ).all()
    return ok_response(request, {"sessions": [session_data(item) for item in sessions]})


@router.post("/sessions/revoke-all")
def revoke_all_sessions(
    request: Request,
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    session = active_session_from_cookie(request, db, settings)
    if session is None:
        return error_response(request, "UNAUTHENTICATED", "Authentication required", 401)

    now = utc_now()
    active_sessions = db.scalars(
        select(Session)
        .where(Session.user_id == session.user_id)
        .where(Session.status == "active")
    ).all()
    for item in active_sessions:
        item.status = "revoked"
        item.revoked_at = now

    record_audit_event(
        db,
        request,
        user_id=session.user_id,
        action="auth.sessions_revoked_all",
        resource_type="session",
        metadata={"count": len(active_sessions)},
    )
    db.commit()

    response = ok_response(request, {"revokedCount": len(active_sessions)})
    clear_session_cookie(response, settings)
    return response


@router.delete("/sessions/{session_id}")
def revoke_session(
    session_id: str,
    request: Request,
    db: DbSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    session = active_session_from_cookie(request, db, settings)
    if session is None:
        return error_response(request, "UNAUTHENTICATED", "Authentication required", 401)

    target_session = db.scalar(
        select(Session)
        .where(Session.id == session_id)
        .where(Session.user_id == session.user_id)
        .where(Session.status == "active")
    )
    if target_session is None:
        return error_response(request, "NOT_FOUND", "Session not found", 404)

    target_session.status = "revoked"
    target_session.revoked_at = utc_now()
    record_audit_event(
        db,
        request,
        user_id=session.user_id,
        action="auth.session_revoked",
        resource_type="session",
        resource_id=target_session.id,
    )
    db.commit()
    return ok_response(request, {"revoked": True})
