# Pocket ID / Passkey OIDC 单点登录接入指南

PasswdMan2 支持基于机密后端客户端的 OIDC Authorization Code + PKCE（`S256`）单点登录（Pocket ID + Passkey），同时完整保留原有本地用户 ID（`users.id`）、保险库 ID（`vaults.id`）、本地会话（`sessions`）、审计日志与客户端 Vault Key 加密边界。

## 安全与加密边界

- **Passkey 仅用于身份认证**：Pocket ID / Passkey 仅完成应用会话登录，不派生 Vault Key，不向服务端或 IdP 传递主密码或解密后的条目数据。
- **独立主密码解锁**：OIDC 登录成功后仍须输入原主密码在客户端解密 Vault Key；已有保险库密文、密钥封装、条目数据和用户 ID 均保持不变。
- **严格显式身份绑定**：登录严格按 `user_oidc_identities(issuer, subject)` 匹配本地用户，绝不按相同邮箱自动关联已有账号。
- **拆分注册与 Vault 初始化**：已有 Vault 禁止重新初始化或覆盖（`POST /api/vault/init` 返回 `409 VAULT_ALREADY_EXISTS`）；仅经 `OIDC_PROVISION_SUBJECTS` 明确授权的新用户首次登录后可在 `/vault/init` 于客户端生成并加密 Vault Key。
- **内存密钥清理**：退出登录、会话失效、空闲超时或切换用户时立即清除内存中的 Vault Key。
- **不共享跨应用 Cookie**：PasswdMan2 保留独立的同域 `HttpOnly` Cookie（`passwdman2_session`），与 Flow Ledger 2 通过共享 Pocket ID 会话实现免重复认证。

## 环境变量（仅后端）

严禁将真实密钥提交到 Git 仓库或暴露给前端。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AUTH_MODE` | `local` | `local`（仅本地密码）、`hybrid`（密码 + OIDC 并存，用于绑定过渡）、`oidc`（仅 OIDC，关闭旧密码登录/注册并拒绝旧密码会话）。 |
| `OIDC_ISSUER` | `""` | Pocket ID 规范 Issuer URL（生产环境必须 `https://`）。 |
| `OIDC_CLIENT_ID` | `""` | Pocket ID 为 PasswdMan2 分配的机密 Client ID。 |
| `OIDC_CLIENT_SECRET` | `""` | 机密 Client Secret，仅存放在服务器 `.env`。 |
| `OIDC_REDIRECT_URI` | `""` | 精确回调地址（如 `https://<vault-domain>/api/auth/oidc/callback`，不得含 query 或 fragment）。 |
| `OIDC_SCOPES` | `openid profile email` | 必须包含 `openid`。 |
| `OIDC_PROVIDER_NAME` | `Pocket ID` | 登录页与设置页展示的身份提供方名称。 |
| `OIDC_TIMEOUT_SECONDS` | `10` | OIDC Discovery / JWKS / Token 请求超时（1–30 秒）。 |
| `OIDC_SESSION_TTL_MINUTES` | `480` | OIDC 登录签发的较短本地会话有效期（分钟，5–1440）。 |
| `OIDC_PROVISION_SUBJECTS` | `""` | 逗号分隔的 Pocket ID `sub` 白名单，允许首次登录自动创建无 Vault 的新本地账号；留空则禁止自动创建。 |

## 独立 IdP 恢复注意事项（重要）

**切勿**将唯一的 Pocket ID Passkey 或 IdP 恢复凭据仅保存在 PasswdMan2 保险库内，以免主认证器丢失时陷入“无法登录 Pocket ID → 无法打开保险库取恢复方式”的循环锁死。请务必提前在 Pocket ID 注册至少两枚独立 Passkey，并在保险库之外独立离线保存 IdP 恢复方式。

## 分阶段切换步骤（`local` → `hybrid` → `oidc`）

1. **切换前备份**：执行 `./backup-postgres.sh` 并使用 `./restore-postgres-test.sh` 验证备份可恢复。
2. **阶段一（`hybrid` 过渡绑定）**：
   - 在服务器 `.env` 配置 `AUTH_MODE=hybrid`、`OIDC_ISSUER`、`OIDC_CLIENT_ID`、`OIDC_CLIENT_SECRET`、`OIDC_REDIRECT_URI`、`SESSION_COOKIE_SECURE=true`、`OIDC_SESSION_TTL_MINUTES`。
   - 部署并执行 `docker compose exec -T backend alembic upgrade head`。
   - 使用原有邮箱和密码登录并用主密码解锁 Vault，进入 **Settings → Pocket ID SSO** 点击 **Bind Pocket ID Identity** 完成显式绑定。
   - 退出后改用 **Sign in with Pocket ID (Passkey)** 登录，验证仍需主密码解锁、原有数据完整，并与 Flow Ledger 2 验证跨应用 SSO。
3. **阶段二（`oidc` 正式切换，须经人工确认）**：
   - 联合验收通过后将 `.env` 中 `AUTH_MODE` 改为 `oidc` 并重启 `backend`。
   - 此时 `POST /api/auth/login`、`POST /api/auth/register` 及历史密码会话均被拒绝。

## 紧急撤销与回滚

- **退出与全设备撤销**：点击 **Sign out** 撤销当前本地会话并清除内存 Vault Key；点击 **Sign out all**（`POST /api/auth/sessions/revoke-all`）可立即撤销该账号所有设备的 PasswdMan2 会话。两者均不自动退出 Pocket ID 全局会话。
- **快速回滚**：将服务器 `.env` 中 `AUTH_MODE` 改回 `hybrid` 或 `local` 并重启 `backend` 容器即可恢复本地密码登录，无需破坏性数据库降级，既有 `users` 与 `vaults` 密文数据不受影响。
