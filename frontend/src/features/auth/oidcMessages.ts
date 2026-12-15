export function getOidcErrorMessage(code: string | null): string | null {
  if (!code) {
    return null;
  }

  switch (code) {
    case 'unmapped':
      return 'This Pocket ID account is not bound to a PasswdMan2 user. Sign in with your existing password in hybrid mode and bind it in Settings first.';
    case 'access_denied':
      return 'Sign-in was canceled or denied at the identity provider.';
    case 'invalid_state':
      return 'Sign-in session expired or failed CSRF verification. Please try again.';
    case 'account_disabled':
      return 'This account is disabled and cannot sign in.';
    case 'already_bound':
      return 'This Pocket ID identity is already bound to another PasswdMan2 account.';
    case 'provider_unavailable':
      return 'The identity provider is currently unavailable. Please try again later.';
    case 'oidc_disabled':
      return 'Single sign-on is not enabled on this server.';
    case 'callback_failed':
    default:
      return 'Single sign-on verification failed. Please try again.';
  }
}
