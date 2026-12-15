from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import RSAKey
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import app.audit.models  # noqa: F401
import app.auth.models  # noqa: F401
import app.items.models  # noqa: F401
import app.vault.models  # noqa: F401
from app.audit.models import AuditLog
from app.auth.models import OidcAuthState, Session as AuthSession, User, UserOidcIdentity
from app.auth.oidc import (
    OIDC_TX_COOKIE_NAME,
    bind_oidc_identity_for_email,
    clear_oidc_caches,
    sanitize_return_to,
    set_http_transport_override,
)
from app.auth.security import utc_now
from app.crypto.transport import get_nonce_store
from app.db import Base, get_db
from app.main import app
from app.settings import Settings, get_settings
from app.vault.models import Vault
from tests.test_auth import login as password_login
from tests.test_auth import register as password_register


ISSUER = "https://id.example.test"
CLIENT_ID = "passwdman2-client"
CLIENT_SECRET = "synthetic-oidc-client-secret-not-real"
REDIRECT_URI = "https://vault.example.test/api/auth/oidc/callback"


class FakeOidcProvider:
    def __init__(self, issuer: str = ISSUER) -> None:
        self.issuer = issuer
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.jwk = RSAKey.import_key(self.private_key, parameters={"kid": "test-kid-1", "use": "sig"})
        self.alt_key = RSAKey.import_key(
            rsa.generate_private_key(public_exponent=65537, key_size=2048),
            parameters={"kid": "wrong-kid", "use": "sig"},
        )
        self.expected_code = "valid-auth-code"
        self.last_token_form: dict[str, str] = {}
        self.next_claims: dict[str, object] = {}
        self.next_id_token_override: str | None = None
        self.use_wrong_signing_key = False
        self.fail_discovery = False
        self.fail_token = False

    def sign_id_token(self, claims: dict[str, object], *, key: RSAKey | None = None) -> str:
        signing_key = key or (self.alt_key if self.use_wrong_signing_key else self.jwk)
        header = {"alg": "RS256", "kid": signing_key.kid, "typ": "JWT"}
        return jwt.encode(header, claims, signing_key)

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == f"{self.issuer}/.well-known/openid-configuration":
                if self.fail_discovery:
                    return httpx.Response(503, json={"error": "unavailable"})
                return httpx.Response(
                    200,
                    json={
                        "issuer": self.issuer,
                        "authorization_endpoint": f"{self.issuer}/authorize",
                        "token_endpoint": f"{self.issuer}/api/oidc/token",
                        "jwks_uri": f"{self.issuer}/.well-known/jwks.json",
                    },
                )
            if url == f"{self.issuer}/.well-known/jwks.json":
                return httpx.Response(200, json={"keys": [self.jwk.as_dict(private=False)]})
            if url == f"{self.issuer}/api/oidc/token":
                if self.fail_token:
                    return httpx.Response(502, json={"error": "server_error"})
                parsed = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
                self.last_token_form = parsed
                if parsed.get("code") != self.expected_code:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                if parsed.get("client_id") != CLIENT_ID or parsed.get("client_secret") != CLIENT_SECRET:
                    return httpx.Response(401, json={"error": "invalid_client"})
                token = self.next_id_token_override or self.sign_id_token(self.next_claims)
                return httpx.Response(200, json={"access_token": "unused", "id_token": token})
            return httpx.Response(404)

        return httpx.MockTransport(handler)


def make_oidc_settings(**overrides) -> Settings:
    base = {
        "app_env": "test",
        "auth_mode": "hybrid",
        "oidc_issuer": ISSUER,
        "oidc_client_id": CLIENT_ID,
        "oidc_client_secret": CLIENT_SECRET,
        "oidc_redirect_uri": REDIRECT_URI,
        "oidc_scopes": "openid profile email",
        "oidc_provider_name": "Pocket ID",
        "oidc_session_ttl_minutes": 120,
        "session_ttl_minutes": 1440,
        "session_cookie_secure": False,
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture()
def oidc_env(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'oidc.db'}", connect_args={"check_same_thread": False})
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    get_nonce_store().clear()
    clear_oidc_caches()

    provider = FakeOidcProvider()
    set_http_transport_override(provider.transport())
    current_settings = {"value": make_oidc_settings()}

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    def override_get_settings():
        return current_settings["value"]

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_settings] = override_get_settings
    try:
        with TestClient(app) as client:
            yield client, TestingSessionLocal, provider, current_settings
    finally:
        app.dependency_overrides.clear()
        set_http_transport_override(None)
        clear_oidc_caches()


def _pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def _default_claims(nonce: str, sub: str = "pocket-sub-1", email: str = "alice@example.com", **extra) -> dict[str, object]:
    now_ts = int(utc_now().timestamp())
    claims: dict[str, object] = {
        "iss": ISSUER,
        "sub": sub,
        "aud": CLIENT_ID,
        "exp": now_ts + 300,
        "iat": now_ts,
        "nonce": nonce,
        "email": email,
    }
    claims.update(extra)
    return claims


def test_settings_validate_oidc_configuration() -> None:
    local = Settings(auth_mode="local")
    assert not local.oidc_enabled
    assert local.password_login_enabled

    with pytest.raises(ValueError, match="AUTH_MODE"):
        Settings(auth_mode="invalid")

    with pytest.raises(ValueError, match="OIDC_ISSUER"):
        Settings(auth_mode="hybrid")

    with pytest.raises(ValueError, match="exact HTTP\\(S\\) URL"):
        Settings(
            app_env="production",
            auth_mode="oidc",
            oidc_issuer="http://id.example.test",
            oidc_client_id=CLIENT_ID,
            oidc_client_secret=CLIENT_SECRET,
            oidc_redirect_uri=REDIRECT_URI,
        )

    with pytest.raises(ValueError, match="openid"):
        make_oidc_settings(oidc_scopes="profile email")


def test_sanitize_return_to_blocks_open_redirects() -> None:
    assert sanitize_return_to("/settings") == "/settings"
    assert sanitize_return_to("/vault?tab=all") == "/vault?tab=all"
    assert sanitize_return_to("https://evil.example/steal") == "/vault"
    assert sanitize_return_to("//evil.example/steal") == "/vault"
    assert sanitize_return_to("/\\evil.example") == "/vault"
    assert sanitize_return_to("/login") == "/vault"
    assert sanitize_return_to("/register") == "/vault"


def test_auth_config_endpoint_reflects_mode(oidc_env) -> None:
    client, _, _, current_settings = oidc_env

    resp = client.get("/api/auth/config")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json()["data"] == {
        "authMode": "hybrid",
        "passwordLoginEnabled": True,
        "registrationEnabled": True,
        "oidcEnabled": True,
        "oidcProviderName": "Pocket ID",
    }

    current_settings["value"] = make_oidc_settings(auth_mode="oidc")
    resp_oidc = client.get("/api/auth/config")
    assert resp_oidc.json()["data"]["passwordLoginEnabled"] is False
    assert resp_oidc.json()["data"]["registrationEnabled"] is False
    assert resp_oidc.json()["data"]["oidcEnabled"] is True


def test_explicit_bind_and_oidc_login_preserves_user_and_vault(oidc_env) -> None:
    client, session_factory, provider, current_settings = oidc_env

    reg = password_register(client, email="alice@example.com", encrypted_vault_key="wrapped-vault-key-original")
    assert reg.status_code == 201
    original_user_id = reg.json()["data"]["user"]["id"]
    original_vault_id = reg.json()["data"]["vault"]["id"]

    login_resp = password_login(client, email="alice@example.com")
    assert login_resp.status_code == 200
    password_session_id = login_resp.json()["data"]["session"]["id"]

    # Bind Pocket ID identity while authenticated in hybrid mode.
    bind_start = client.post("/api/auth/oidc/bind", json={"returnTo": "/settings"})
    assert bind_start.status_code == 200
    auth_url = bind_start.json()["data"]["authorizationUrl"]
    params = parse_qs(urlsplit(auth_url).query)
    assert params["response_type"] == ["code"]
    assert params["client_id"] == [CLIENT_ID]
    assert params["redirect_uri"] == [REDIRECT_URI]
    assert params["code_challenge_method"] == ["S256"]
    state = params["state"][0]
    nonce = params["nonce"][0]

    provider.next_claims = _default_claims(nonce=nonce, sub="pocket-alice-sub")
    bind_cb = client.get(
        "/api/auth/oidc/callback",
        params={"code": provider.expected_code, "state": state},
        follow_redirects=False,
    )
    assert bind_cb.status_code == 302
    assert bind_cb.headers["location"] == "/settings?oidcBound=1"
    assert _pkce_challenge(provider.last_token_form["code_verifier"]) == params["code_challenge"][0]
    assert provider.last_token_form["redirect_uri"] == REDIRECT_URI

    session_info = client.get("/api/auth/session")
    assert session_info.status_code == 200
    assert session_info.json()["data"]["user"]["oidcBound"] is True
    assert session_info.json()["data"]["user"]["oidcIssuer"] == ISSUER
    assert session_info.json()["data"]["user"]["hasVault"] is True

    # Switch to strict OIDC mode: password session and password endpoints must be rejected.
    current_settings["value"] = make_oidc_settings(auth_mode="oidc")
    assert client.get("/api/auth/session").status_code == 401
    assert password_login(client, email="alice@example.com").status_code == 403
    assert password_register(client, email="bob@example.com").status_code == 403

    # Sign in via Pocket ID OIDC.
    oidc_start = client.get("/api/auth/oidc/login", params={"returnTo": "/vault"}, follow_redirects=False)
    assert oidc_start.status_code == 302
    login_params = parse_qs(urlsplit(oidc_start.headers["location"]).query)
    login_state = login_params["state"][0]
    login_nonce = login_params["nonce"][0]

    provider.next_claims = _default_claims(nonce=login_nonce, sub="pocket-alice-sub")
    oidc_cb = client.get(
        "/api/auth/oidc/callback",
        params={"code": provider.expected_code, "state": login_state},
        follow_redirects=False,
    )
    assert oidc_cb.status_code == 302
    assert oidc_cb.headers["location"] == "/vault"

    # Session rotated, shorter OIDC TTL applied, original user & vault preserved unchanged.
    me = client.get("/api/auth/session")
    assert me.status_code == 200
    assert me.json()["data"]["user"]["id"] == original_user_id
    new_session_id = me.json()["data"]["session"]["id"]
    assert new_session_id != password_session_id

    vault_resp = client.get("/api/vault")
    assert vault_resp.status_code == 200
    assert vault_resp.json()["data"]["vault"]["id"] == original_vault_id
    assert vault_resp.json()["data"]["vault"]["encryptedVaultKey"] == "wrapped-vault-key-original"

    # Re-initializing an existing vault is strictly forbidden.
    reinit = client.post("/api/vault/init", json={"encryptedVaultKey": "overwrite-attempt"})
    assert reinit.status_code == 409
    assert reinit.json()["error"]["code"] == "VAULT_ALREADY_EXISTS"
    assert client.get("/api/vault").json()["data"]["vault"]["encryptedVaultKey"] == "wrapped-vault-key-original"

    # Unbinding in strict oidc mode is forbidden.
    assert client.delete("/api/auth/oidc/binding").status_code == 409

    with session_factory() as db:
        old_sess = db.get(AuthSession, password_session_id)
        new_sess = db.get(AuthSession, new_session_id)
        assert old_sess is not None and old_sess.status == "revoked"
        assert new_sess is not None and new_sess.auth_method == "oidc"
        ttl_delta = new_sess.expires_at - new_sess.created_at
        assert ttl_delta == timedelta(minutes=120)
        actions = set(db.scalars(select(AuditLog.action).where(AuditLog.user_id == original_user_id)).all())
        assert {"auth.oidc_bound", "auth.oidc_login"}.issubset(actions)


def test_email_matching_does_not_auto_bind_and_disabled_user_is_rejected(oidc_env) -> None:
    client, session_factory, provider, _ = oidc_env

    reg = password_register(client, email="alice@example.com")
    user_id = reg.json()["data"]["user"]["id"]

    # Unmapped OIDC subject with the same email must NOT auto-link to alice@example.com.
    start = client.get("/api/auth/oidc/login", follow_redirects=False)
    params = parse_qs(urlsplit(start.headers["location"]).query)
    provider.next_claims = _default_claims(nonce=params["nonce"][0], sub="unbound-sub", email="alice@example.com")
    cb = client.get(
        "/api/auth/oidc/callback",
        params={"code": provider.expected_code, "state": params["state"][0]},
        follow_redirects=False,
    )
    assert cb.status_code == 302
    assert cb.headers["location"] == "/login?oidcError=unmapped"
    assert client.get("/api/auth/session").status_code == 401

    # Explicitly bind via admin helper, then disable the local user and verify OIDC login is denied.
    with session_factory() as db:
        bind_oidc_identity_for_email(db, email="alice@example.com", issuer=ISSUER, subject="bound-sub")
        user = db.get(User, user_id)
        assert user is not None
        user.status = "disabled"
        db.commit()

    start2 = client.get("/api/auth/oidc/login", follow_redirects=False)
    params2 = parse_qs(urlsplit(start2.headers["location"]).query)
    provider.next_claims = _default_claims(nonce=params2["nonce"][0], sub="bound-sub", email="alice@example.com")
    cb2 = client.get(
        "/api/auth/oidc/callback",
        params={"code": provider.expected_code, "state": params2["state"][0]},
        follow_redirects=False,
    )
    assert cb2.status_code == 302
    assert cb2.headers["location"] == "/login?oidcError=account_disabled"
    assert client.get("/api/auth/session").status_code == 401


def test_oidc_callback_rejects_replay_csrf_and_tampered_tokens(oidc_env) -> None:
    client, session_factory, provider, _ = oidc_env

    password_register(client, email="alice@example.com")
    with session_factory() as db:
        bind_oidc_identity_for_email(db, email="alice@example.com", issuer=ISSUER, subject="alice-sub")

    # 1. Missing tx cookie (CSRF) rejected.
    start = client.get("/api/auth/oidc/login", follow_redirects=False)
    params = parse_qs(urlsplit(start.headers["location"]).query)
    client.cookies.delete(OIDC_TX_COOKIE_NAME, path="/api/auth/oidc")
    cb_csrf = client.get(
        "/api/auth/oidc/callback",
        params={"code": provider.expected_code, "state": params["state"][0]},
        follow_redirects=False,
    )
    assert cb_csrf.headers["location"] == "/login?oidcError=invalid_state"

    # 2. Successful callback followed by immediate replay of same code/state rejected.
    start2 = client.get("/api/auth/oidc/login", follow_redirects=False)
    params2 = parse_qs(urlsplit(start2.headers["location"]).query)
    tx_cookie_value = client.cookies.get(OIDC_TX_COOKIE_NAME, path="/api/auth/oidc")
    provider.next_claims = _default_claims(nonce=params2["nonce"][0], sub="alice-sub")
    cb_ok = client.get(
        "/api/auth/oidc/callback",
        params={"code": provider.expected_code, "state": params2["state"][0]},
        follow_redirects=False,
    )
    assert cb_ok.headers["location"] == "/vault"

    cb_replay = client.get(
        "/api/auth/oidc/callback",
        params={"code": provider.expected_code, "state": params2["state"][0]},
        headers={"Cookie": f"{OIDC_TX_COOKIE_NAME}={tx_cookie_value}"},
        follow_redirects=False,
    )
    assert cb_replay.headers["location"] == "/login?oidcError=invalid_state"

    # 3. Wrong issuer, wrong audience, wrong nonce, expired token, alg=none, wrong signature.
    bad_cases = [
        lambda n: _default_claims(nonce=n, sub="alice-sub", iss="https://evil.example.test"),
        lambda n: _default_claims(nonce=n, sub="alice-sub", aud="other-client"),
        lambda n: _default_claims(nonce=n, sub="alice-sub", aud=[CLIENT_ID, "extra"], azp="extra"),
        lambda n: _default_claims(nonce="wrong-nonce", sub="alice-sub"),
        lambda n: _default_claims(nonce=n, sub="alice-sub", exp=int((utc_now() - timedelta(minutes=5)).timestamp())),
    ]
    for build_claims in bad_cases:
        s = client.get("/api/auth/oidc/login", follow_redirects=False)
        p = parse_qs(urlsplit(s.headers["location"]).query)
        provider.next_claims = build_claims(p["nonce"][0])
        r = client.get(
            "/api/auth/oidc/callback",
            params={"code": provider.expected_code, "state": p["state"][0]},
            follow_redirects=False,
        )
        assert r.headers["location"] == "/login?oidcError=callback_failed"

    # alg=none unsigned JWT rejected.
    s_none = client.get("/api/auth/oidc/login", follow_redirects=False)
    p_none = parse_qs(urlsplit(s_none.headers["location"]).query)
    h_b64 = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).rstrip(b"=").decode()
    b_b64 = base64.urlsafe_b64encode(json.dumps(_default_claims(nonce=p_none["nonce"][0], sub="alice-sub")).encode()).rstrip(b"=").decode()
    provider.next_id_token_override = f"{h_b64}.{b_b64}."
    r_none = client.get(
        "/api/auth/oidc/callback",
        params={"code": provider.expected_code, "state": p_none["state"][0]},
        follow_redirects=False,
    )
    provider.next_id_token_override = None
    assert r_none.headers["location"] == "/login?oidcError=callback_failed"

    # Wrong signing key rejected.
    s_sig = client.get("/api/auth/oidc/login", follow_redirects=False)
    p_sig = parse_qs(urlsplit(s_sig.headers["location"]).query)
    provider.use_wrong_signing_key = True
    provider.next_claims = _default_claims(nonce=p_sig["nonce"][0], sub="alice-sub")
    r_sig = client.get(
        "/api/auth/oidc/callback",
        params={"code": provider.expected_code, "state": p_sig["state"][0]},
        follow_redirects=False,
    )
    provider.use_wrong_signing_key = False
    assert r_sig.headers["location"] == "/login?oidcError=callback_failed"

    # Access denied error from IdP.
    s_deny = client.get("/api/auth/oidc/login", follow_redirects=False)
    p_deny = parse_qs(urlsplit(s_deny.headers["location"]).query)
    r_deny = client.get(
        "/api/auth/oidc/callback",
        params={"error": "access_denied", "state": p_deny["state"][0]},
        follow_redirects=False,
    )
    assert r_deny.headers["location"] == "/login?oidcError=access_denied"


def test_authorized_new_oidc_user_provisions_then_initializes_vault_once(oidc_env) -> None:
    client, session_factory, provider, current_settings = oidc_env
    current_settings["value"] = make_oidc_settings(
        auth_mode="oidc",
        oidc_provision_subjects="new-authorized-sub",
    )

    start = client.get("/api/auth/oidc/login", follow_redirects=False)
    params = parse_qs(urlsplit(start.headers["location"]).query)
    provider.next_claims = _default_claims(
        nonce=params["nonce"][0],
        sub="new-authorized-sub",
        email="newuser@example.com",
    )
    cb = client.get(
        "/api/auth/oidc/callback",
        params={"code": provider.expected_code, "state": params["state"][0]},
        follow_redirects=False,
    )
    assert cb.status_code == 302
    assert cb.headers["location"] == "/vault/init"

    session_resp = client.get("/api/auth/session")
    assert session_resp.status_code == 200
    assert session_resp.json()["data"]["user"]["hasVault"] is False
    assert session_resp.json()["data"]["user"]["oidcBound"] is True

    # Vault does not exist yet.
    assert client.get("/api/vault").status_code == 404

    # Client initializes vault with client-encrypted Vault Key.
    init_resp = client.post("/api/vault/init", json={"encryptedVaultKey": "client-encrypted-key-v1"})
    assert init_resp.status_code == 201
    assert init_resp.json()["data"]["vault"]["encryptedVaultKey"] == "client-encrypted-key-v1"
    assert client.get("/api/auth/session").json()["data"]["user"]["hasVault"] is True

    # Second initialization attempt is rejected without overwriting.
    second_init = client.post("/api/vault/init", json={"encryptedVaultKey": "malicious-overwrite"})
    assert second_init.status_code == 409
    assert client.get("/api/vault").json()["data"]["vault"]["encryptedVaultKey"] == "client-encrypted-key-v1"

    with session_factory() as db:
        vaults = db.scalars(select(Vault)).all()
        assert len(vaults) == 1
        identities = db.scalars(select(UserOidcIdentity)).all()
        assert len(identities) == 1
        assert identities[0].subject == "new-authorized-sub"


def test_emergency_revoke_all_sessions(oidc_env) -> None:
    client, session_factory, _, _ = oidc_env
    password_register(client, email="alice@example.com")

    # Create two active sessions using two independent clients.
    with TestClient(app) as client_b:
        assert password_login(client, email="alice@example.com").status_code == 200
        assert password_login(client_b, email="alice@example.com").status_code == 200
        assert len(client.get("/api/auth/sessions").json()["data"]["sessions"]) == 2

        revoke_all = client.post("/api/auth/sessions/revoke-all")
        assert revoke_all.status_code == 200
        assert revoke_all.json()["data"]["revokedCount"] == 2

        assert client.get("/api/auth/session").status_code == 401
        assert client_b.get("/api/auth/session").status_code == 401

    with session_factory() as db:
        active = db.scalars(select(AuthSession).where(AuthSession.status == "active")).all()
        assert active == []
