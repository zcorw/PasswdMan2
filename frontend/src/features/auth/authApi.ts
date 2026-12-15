import { apiRequest } from '../../lib/apiClient';
import { encryptedPost } from '../../lib/encryptedApiClient';
import type {
  AuthConfig,
  AuthSessionResult,
  AuthUser,
  LoginCredentials,
  LogoutResult,
  OidcBindStartResult,
  RegisterCredentials,
  RegisterResult,
  RevokeAllSessionsResult,
} from './authTypes';

export function getAuthConfig(): Promise<AuthConfig> {
  return apiRequest<AuthConfig>('/api/auth/config');
}

export function buildOidcLoginUrl(returnTo = '/vault'): string {
  const safeTarget = returnTo.startsWith('/') && !returnTo.startsWith('//') ? returnTo : '/vault';
  return `/api/auth/oidc/login?returnTo=${encodeURIComponent(safeTarget)}`;
}

export function startOidcBind(returnTo = '/settings'): Promise<OidcBindStartResult> {
  return apiRequest<OidcBindStartResult>('/api/auth/oidc/bind', {
    body: { returnTo },
    method: 'POST',
  });
}

export function unbindOidcIdentity(): Promise<{ user: AuthUser }> {
  return apiRequest<{ user: AuthUser }>('/api/auth/oidc/binding', {
    method: 'DELETE',
  });
}

export function revokeAllSessions(): Promise<RevokeAllSessionsResult> {
  return apiRequest<RevokeAllSessionsResult>('/api/auth/sessions/revoke-all', {
    method: 'POST',
  });
}

export function login(credentials: LoginCredentials): Promise<AuthSessionResult> {
  return encryptedPost<AuthSessionResult>('/api/auth/login', credentials);
}

export function register(credentials: RegisterCredentials): Promise<RegisterResult> {
  return encryptedPost<RegisterResult>('/api/auth/register', credentials);
}

export function logout(): Promise<LogoutResult> {
  return apiRequest<LogoutResult>('/api/auth/logout', { method: 'POST' });
}

export function currentSession(): Promise<AuthSessionResult> {
  return apiRequest<AuthSessionResult>('/api/auth/session');
}
