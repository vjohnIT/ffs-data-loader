#!/usr/bin/env bash
# One time: create the storage account that holds Terraform state, and write terraform/backend.hcl.
#   az login
#   bash scripts/bootstrap-state.sh            (LOCATION=eastus2 PREFIX=ffs to change)
set -euo pipefail
cd "$(dirname "$0")/.."
LOCATION="${LOCATION:-eastus2}"
PREFIX="${PREFIX:-ffs}"
[[ "$PREFIX" =~ ^[a-z][a-z0-9]{1,7}$ ]] || { echo "PREFIX must be 2-8 lowercase letters or digits." >&2; exit 1; }
[[ "$LOCATION" =~ ^[a-z0-9]+$ ]] || { echo "LOCATION must be an Azure region name like eastus2." >&2; exit 1; }
RG="rg-${PREFIX}-tfstate"
CONTAINER="tfstate"

az account show -o none || { echo "Run az login first." >&2; exit 1; }
ME="$(az ad signed-in-user show --query id -o tsv)"

az group create -n "$RG" -l "$LOCATION" --tags app=ffs-doctor-finder part=tfstate -o none
ACCOUNT="$(az storage account list -g "$RG" --query '[0].name' -o tsv)"
if [ -z "$ACCOUNT" ]; then
  ACCOUNT="st${PREFIX}tf$(LC_ALL=C tr -dc 'a-z0-9' </dev/urandom | head -c 8 || true)"
  az storage account create -n "$ACCOUNT" -g "$RG" -l "$LOCATION" --sku Standard_LRS --kind StorageV2 \
    --min-tls-version TLS1_2 --allow-blob-public-access false --allow-shared-key-access false \
    --https-only true --allow-cross-tenant-replication false -o none
  az storage account blob-service-properties update -n "$ACCOUNT" -g "$RG" \
    --enable-versioning true --enable-delete-retention true --delete-retention-days 30 -o none
fi
ID="$(az storage account show -n "$ACCOUNT" -g "$RG" --query id -o tsv)"
if [ "$(az role assignment list --assignee "$ME" --scope "$ID" --role 'Storage Blob Data Contributor' --query 'length(@)' -o tsv)" = "0" ]; then
  az role assignment create --assignee-object-id "$ME" --assignee-principal-type User \
    --role "Storage Blob Data Contributor" --scope "$ID" -o none
  echo "Waiting 60s for the new role to apply..."; sleep 60
fi
az storage container create -n "$CONTAINER" --account-name "$ACCOUNT" --auth-mode login -o none

cat > terraform/backend.hcl <<HCL
resource_group_name  = "$RG"
storage_account_name = "$ACCOUNT"
container_name       = "$CONTAINER"
key                  = "ffs-data-loader.tfstate"
use_azuread_auth     = true
HCL
echo "State storage ready: $ACCOUNT. Wrote terraform/backend.hcl."
echo "Next: cd terraform && terraform init -backend-config=backend.hcl && terraform apply"
