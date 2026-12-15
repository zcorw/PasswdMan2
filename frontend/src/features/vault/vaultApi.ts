import { apiRequest } from '../../lib/apiClient';
import type { VaultRecord, VaultSyncPayload } from './vaultTypes';

export function initVault(payload: {
  encryptedVaultKey: string;
  name?: string;
}): Promise<{ vault: VaultRecord }> {
  return apiRequest<{ vault: VaultRecord }>('/api/vault/init', {
    body: payload,
    method: 'POST',
  });
}

export function getVault(): Promise<{ vault: VaultRecord }> {
  return apiRequest<{ vault: VaultRecord }>('/api/vault');
}

export function syncVault(payload: VaultSyncPayload): Promise<{ vault: VaultRecord }> {
  return apiRequest<{ vault: VaultRecord }>('/api/vault', {
    body: payload,
    method: 'PUT',
  });
}

