from __future__ import annotations

from pydantic import BaseModel, Field


class VaultInitPayload(BaseModel):
    encrypted_vault_key: str = Field(alias="encryptedVaultKey", min_length=1, max_length=65536)
    name: str = Field(default="Personal Vault", min_length=1, max_length=128)

    model_config = {"populate_by_name": True}


class VaultSyncPayload(BaseModel):
    encrypted_vault_key: str | None = Field(default=None, alias="encryptedVaultKey", min_length=1, max_length=65536)
    encrypted_data: str = Field(alias="encryptedData", max_length=5_000_000)

    model_config = {"populate_by_name": True}
