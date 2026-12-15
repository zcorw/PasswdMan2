import { Alert, Button, Stack, TextField, Typography } from '@mui/material';
import { FormEvent, useState } from 'react';
import { Navigate, useNavigate } from 'react-router-dom';

import { useAuth } from '../features/auth/authStore';
import { initVault } from '../features/vault/vaultApi';
import { useVaultKey } from '../features/vault/vaultKeyStore';
import { MobileAppLayout } from '../layouts/MobileAppLayout';
import { routes } from '../routePaths';

export function VaultInitPage() {
  const navigate = useNavigate();
  const { logout, restoreSession, user } = useAuth();
  const { clearVaultKey, createEncryptedVaultKey, vaultKey } = useVaultKey();
  const [masterPassword, setMasterPassword] = useState('');
  const [confirmMasterPassword, setConfirmMasterPassword] = useState('');
  const [formError, setFormError] = useState('');
  const [isSubmitting, setIsSubmitting] = useState(false);

  if (user?.hasVault === true) {
    return <Navigate to={vaultKey ? routes.vault : routes.vaultUnlock} replace />;
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setFormError('');

    if (masterPassword.length < 8) {
      setFormError('Master password must be at least 8 characters.');
      return;
    }

    if (masterPassword !== confirmMasterPassword) {
      setFormError('Master passwords do not match.');
      return;
    }

    setIsSubmitting(true);
    try {
      const encryptedVaultKey = await createEncryptedVaultKey(masterPassword);
      await initVault({ encryptedVaultKey });
      await restoreSession();
      navigate(routes.vault, { replace: true });
    } catch (error) {
      clearVaultKey();
      setFormError(error instanceof Error ? error.message : 'Unable to initialize vault.');
    } finally {
      setIsSubmitting(false);
    }
  }

  async function handleSignOut() {
    clearVaultKey();
    await logout();
    navigate(routes.login, { replace: true });
  }

  return (
    <MobileAppLayout>
      <Stack component="form" noValidate spacing={3} onSubmit={handleSubmit} sx={{ pt: 0.5 }}>
        <Stack spacing={1.5}>
          <Typography variant="h2" component="h1">
            Initialize vault
          </Typography>
          <Typography variant="body1" color="text.secondary" sx={{ maxWidth: 320 }}>
            Set an independent master password to generate and encrypt your Vault Key on this device.
          </Typography>
        </Stack>

        <Alert severity="info">
          Your Passkey only signs you in. Your master password is never sent to the server or the identity provider.
        </Alert>

        <Stack spacing={2}>
          <Stack spacing={0.75}>
            <Typography variant="body2" color="text.secondary" fontWeight={500}>
              Master password
            </Typography>
            <TextField
              autoComplete="new-password"
              fullWidth
              name="masterPassword"
              onChange={(event) => {
                setMasterPassword(event.target.value);
                setFormError('');
              }}
              type="password"
              value={masterPassword}
            />
          </Stack>

          <Stack spacing={0.75}>
            <Typography variant="body2" color="text.secondary" fontWeight={500}>
              Confirm master password
            </Typography>
            <TextField
              autoComplete="new-password"
              fullWidth
              name="confirmMasterPassword"
              onChange={(event) => {
                setConfirmMasterPassword(event.target.value);
                setFormError('');
              }}
              type="password"
              value={confirmMasterPassword}
            />
          </Stack>
        </Stack>

        {formError ? (
          <Typography color="error" variant="body2">
            {formError}
          </Typography>
        ) : null}

        <Stack spacing={1.5}>
          <Button disabled={isSubmitting} type="submit" variant="contained" fullWidth sx={{ minHeight: 50 }}>
            {isSubmitting ? 'Initializing vault' : 'Initialize vault'}
          </Button>
          <Button type="button" variant="text" fullWidth onClick={handleSignOut}>
            Sign out
          </Button>
        </Stack>
      </Stack>
    </MobileAppLayout>
  );
}
