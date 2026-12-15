import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  buildOidcLoginUrl,
  getAuthConfig,
  revokeAllSessions,
  startOidcBind,
  unbindOidcIdentity,
} from './authApi';
import { getOidcErrorMessage } from './oidcMessages';
import { initVault } from '../vault/vaultApi';

const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
  vi.restoreAllMocks();
});

function jsonEnvelope(status: number, data: unknown, error: unknown = null): Response {
  return new Response(
    JSON.stringify({
      data,
      error,
      requestId: 'req_oidc',
    }),
    {
      headers: { 'Content-Type': 'application/json' },
      status,
    },
  );
}

describe('OIDC auth helpers and API', () => {
  it('sanitizes returnTo in OIDC login URLs', () => {
    expect(buildOidcLoginUrl('/vault')).toBe('/api/auth/oidc/login?returnTo=%2Fvault');
    expect(buildOidcLoginUrl('/settings?tab=security')).toBe(
      '/api/auth/oidc/login?returnTo=%2Fsettings%3Ftab%3Dsecurity',
    );
    expect(buildOidcLoginUrl('https://evil.example/phish')).toBe('/api/auth/oidc/login?returnTo=%2Fvault');
    expect(buildOidcLoginUrl('//evil.example/phish')).toBe('/api/auth/oidc/login?returnTo=%2Fvault');
  });

  it('maps OIDC error codes to clear messages', () => {
    expect(getOidcErrorMessage(null)).toBeNull();
    expect(getOidcErrorMessage('unmapped')).toContain('not bound');
    expect(getOidcErrorMessage('access_denied')).toContain('canceled or denied');
    expect(getOidcErrorMessage('invalid_state')).toContain('CSRF');
    expect(getOidcErrorMessage('account_disabled')).toContain('disabled');
    expect(getOidcErrorMessage('already_bound')).toContain('already bound');
    expect(getOidcErrorMessage('provider_unavailable')).toContain('unavailable');
    expect(getOidcErrorMessage('unknown_code')).toContain('verification failed');
  });

  it('fetches auth config and invokes OIDC bind/unbind/revoke-all and vault init APIs', async () => {
    const requests: Array<{ method: string; url: string; body: string }> = [];
    const responses = [
      jsonEnvelope(200, {
        authMode: 'hybrid',
        oidcEnabled: true,
        oidcProviderName: 'Pocket ID',
        passwordLoginEnabled: true,
        registrationEnabled: true,
      }),
      jsonEnvelope(200, { authorizationUrl: 'https://id.example.test/authorize?state=abc' }),
      jsonEnvelope(200, {
        user: {
          createdAt: '2026-05-18T09:00:00Z',
          email: 'alice@example.com',
          hasVault: true,
          id: 'user-1',
          oidcBound: false,
          oidcIssuer: null,
          status: 'active',
        },
      }),
      jsonEnvelope(200, { revokedCount: 2 }),
      jsonEnvelope(201, {
        vault: {
          encryptedData: '',
          encryptedVaultKey: 'wrapped-key-v1',
          id: 'vault-1',
          name: 'Personal Vault',
          revision: 1,
          updatedAt: '2026-12-15T00:00:00Z',
        },
      }),
    ];

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const req = input instanceof Request ? input : new Request(input, init);
      requests.push({
        body: await req.clone().text(),
        method: req.method,
        url: req.url,
      });
      return responses.shift()!;
    }) as typeof fetch;

    const config = await getAuthConfig();
    expect(config.authMode).toBe('hybrid');
    expect(config.oidcEnabled).toBe(true);

    const bind = await startOidcBind('/settings');
    expect(bind.authorizationUrl).toContain('https://id.example.test/authorize');

    const unbind = await unbindOidcIdentity();
    expect(unbind.user.oidcBound).toBe(false);

    const revoked = await revokeAllSessions();
    expect(revoked.revokedCount).toBe(2);

    const initialized = await initVault({ encryptedVaultKey: 'wrapped-key-v1' });
    expect(initialized.vault.id).toBe('vault-1');

    expect(requests.map((r) => `${r.method} ${new URL(r.url).pathname}`)).toEqual([
      'GET /api/auth/config',
      'POST /api/auth/oidc/bind',
      'DELETE /api/auth/oidc/binding',
      'POST /api/auth/sessions/revoke-all',
      'POST /api/vault/init',
    ]);
  });
});
