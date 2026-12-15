import { Navigate, useLocation } from 'react-router-dom';
import type { ReactNode } from 'react';

import { routes } from '../../routePaths';
import { useAuth } from '../auth/authStore';
import { useVaultKey } from './vaultKeyStore';

interface VaultUnlockedRouteProps {
  children: ReactNode;
}

export function VaultUnlockedRoute({ children }: VaultUnlockedRouteProps) {
  const { user } = useAuth();
  const { vaultKey } = useVaultKey();
  const location = useLocation();

  if (user?.hasVault === false) {
    return <Navigate to={routes.vaultInit} replace />;
  }

  if (!vaultKey) {
    const next = `${location.pathname}${location.search}`;
    return <Navigate to={`${routes.vaultUnlock}?next=${encodeURIComponent(next)}`} replace />;
  }

  return <>{children}</>;
}
