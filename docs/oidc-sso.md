# Pocket ID / Passkey OIDC SSO Integration Guide

PasswdMan2 supports OpenID Connect (OIDC) Authorization Code Flow + PKCE (`S256`) with a confidential backend client (Pocket ID + Passkeys), while preserving all local user IDs (`users.id`), vault IDs (`vaults.id`), sessions (`sessions`), audit logs, and client-side Vault Key encryption.

## Security & Vault Encryption Boundaries

- **Passkey is Identity Authentication Only**: Pocket ID / Passkey only authenticates your PasswdMan2 session. It never derives the Vault Key, never receives your master password, and never decrypts vault items.
- **Independent Master Password Unlock**: After OIDC sign-in succeeds, you must still unlock your vault with your existing master password on this device. Existing vault ciphertexts, wrapped Vault Keys, items, and user IDs remain completely unchanged.
- **Strict Explicit Identity Binding**: Login resolves users **strictly** by `(issuer, subject)` in `user_oidc_identities`. Email matching never auto-links to an existing user.
- **Split Registration & Vault Initialization**: Existing vaults cannot be re-initialized or overwritten (`POST /api/vault/init` returns `409 VAULT_ALREADY_EXISTS`). New users provisioned via explicit `OIDC_PROVISION_SUBJECTS` initialize their vault client-side at `/vault/init`.
- **In-Memory Vault Key Clearing**: Signing out, session expiration, idle timeout, or switching users clears the in-memory Vault Key immediately.
- **No Shared Cookies**: PasswdMan2 keeps its own host-only `HttpOnly` session cookie (`passwdman2_session`). Cross-app SSO with Flow Ledger 2 happens through Pocket ID's IdP session.

## Environment Variables (Backend Only)

Never commit real secrets to Git or expose `OIDC_CLIENT_SECRET` to the frontend.

| Variable | Default | Description |
| --- | --- | --- |
| `AUTH_MODE` | `local` | `local` (password only), `hybrid` (password + OIDC), or `oidc` (OIDC only; disables local password login, registration, and old password sessions). |
| `OIDC_ISSUER` | `""` | Canonical OIDC issuer URL (must be `https://` in production, e.g. `https://id.example.com`). |
| `OIDC_CLIENT_ID` | `""` | Confidential OIDC client ID registered in Pocket ID for PasswdMan2. |
| `OIDC_CLIENT_SECRET` | `""` | Confidential OIDC client secret stored only in server `.env`. |
| `OIDC_REDIRECT_URI` | `""` | Exact callback URL registered in Pocket ID (e.g. `https://<vault-domain>/api/auth/oidc/callback`, no query/fragment). |
| `OIDC_SCOPES` | `openid profile email` | Must include `openid`. |
| `OIDC_PROVIDER_NAME` | `Pocket ID` | Display name shown on the Login and Settings pages. |
| `OIDC_TIMEOUT_SECONDS` | `10` | HTTP timeout for OIDC discovery, JWKS, and token exchange (1–30s). |
| `OIDC_SESSION_TTL_MINUTES` | `480` | Shorter local session TTL (in minutes, 5–1440) for OIDC-authenticated sessions. |
| `OIDC_PROVISION_SUBJECTS` | `""` | Comma-separated Pocket ID `sub` values explicitly authorized to create a new local account (without a vault) on first sign-in. Leave empty to disallow new account provisioning. |

## Pocket ID Client Configuration

Create a dedicated **confidential** OIDC client for PasswdMan2 in Pocket ID:
- **Callback URL**: `https://<vault-domain>/api/auth/oidc/callback`
- **Grant Type**: Authorization Code
- **PKCE**: Required (`S256`)
- **Client Authentication**: Client Secret (`client_secret_post`)
- **Allowed Users / Groups**: Restrict strictly to authorized users.

## Independent IdP Recovery (Critical)

Do **not** store your only Pocket ID Passkey or IdP recovery credentials inside PasswdMan2's encrypted Vault — otherwise losing your primary authenticator would create a circular lockout (unable to unlock the Vault without signing in via Pocket ID). Always keep at least two independent Passkeys (e.g., separate hardware key / secondary device) and offline IdP recovery materials stored outside PasswdMan2.

## Staged Cutover Runbook (`local` -> `hybrid` -> `oidc`)

1. **Back up before switching**:
   - Run `./backup-postgres.sh` and verify restore with `./restore-postgres-test.sh` before modifying `.env`.
2. **Stage 1 — `hybrid` mode**:
   - Set `AUTH_MODE=hybrid`, `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_REDIRECT_URI`, `SESSION_COOKIE_SECURE=true`, and `OIDC_SESSION_TTL_MINUTES` in server `.env`.
   - Deploy and run `docker compose exec -T backend alembic upgrade head`.
   - Sign in with your existing email + password, unlock the vault with your master password, then open **Settings → Pocket ID SSO → Bind Pocket ID Identity**.
   - Sign out, then sign in via **Sign in with Pocket ID (Passkey)** and unlock your vault with your existing master password. Verify all existing items, audit logs, and import/export work unchanged, and verify cross-app SSO with Flow Ledger 2.
3. **Stage 2 — `oidc` mode (manual confirmation required)**:
   - After joint acceptance passes, set `AUTH_MODE=oidc` in server `.env` and restart `backend`.
   - Local password login (`POST /api/auth/login`), registration (`POST /api/auth/register`), and legacy password-issued sessions are now rejected.

## Emergency Revocation & Rollback

- **Logout vs. Global Revocation**: Clicking **Sign out** revokes the current local PasswdMan2 session and clears the in-memory Vault Key. Clicking **Sign out all** (`POST /api/auth/sessions/revoke-all`) immediately revokes all PasswdMan2 sessions across every device. Neither automatically logs you out of Pocket ID.
- **Rollback to password login**:
  1. Set `AUTH_MODE=hybrid` (or `AUTH_MODE=local`) in server `.env`.
  2. Restart `backend` (`docker compose up -d backend`).
  3. Existing `users.password_hash`, `users.id`, `vaults`, and encrypted items remain intact without destructive database downgrades.
