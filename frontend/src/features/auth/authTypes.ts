export type AuthMode = 'local' | 'hybrid' | 'oidc';

export interface AuthConfig {
  authMode: AuthMode;
  passwordLoginEnabled: boolean;
  registrationEnabled: boolean;
  oidcEnabled: boolean;
  oidcProviderName: string;
}

export interface AuthUser {
  id: string;
  email: string;
  status: string;
  createdAt: string;
  oidcBound?: boolean;
  oidcIssuer?: string | null;
  hasVault?: boolean;
}

export interface AuthSession {
  id: string;
  expiresAt: string;
}

export interface AuthVaultSummary {
  id: string;
  name: string;
  encryptedVaultKey: string;
  revision: number;
}

export interface LoginCredentials {
  email: string;
  password: string;
}

export interface RegisterCredentials extends LoginCredentials {
  encryptedVaultKey: string;
}

export interface AuthSessionResult {
  user: AuthUser;
  session: AuthSession;
}

export interface RegisterResult {
  user: AuthUser;
  vault: AuthVaultSummary;
}

export interface LogoutResult {
  loggedOut: boolean;
}

export interface OidcBindStartResult {
  authorizationUrl: string;
}

export interface RevokeAllSessionsResult {
  revokedCount: number;
}

export type AuthStatus = 'loading' | 'authenticated' | 'unauthenticated';

export interface AuthState {
  error: string | null;
  session: AuthSession | null;
  status: AuthStatus;
  user: AuthUser | null;
}
