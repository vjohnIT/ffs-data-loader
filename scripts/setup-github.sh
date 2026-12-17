#!/usr/bin/env bash
# One time, after your first local `terraform apply`: connect GitHub Actions to Azure and protect main.
#   gh auth login
#   GITHUB_REPO=<you>/ffs-data-loader bash scripts/setup-github.sh
#
# Creates: an Entra app with OpenID Connect sign-in (no secrets in GitHub), its Azure roles, the
# 'production' environment (needs your approval), repository variables, and branch protection on main.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${GITHUB_REPO:?Set GITHUB_REPO=<owner>/<repo>}"
PREFIX="${PREFIX:-ffs}"
# Both end up inside JSON and Entra names below: accept only the characters they can legitimately have
[[ "$GITHUB_REPO" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] || { echo "GITHUB_REPO must look like owner/repo." >&2; exit 1; }
[[ "$PREFIX" =~ ^[a-z][a-z0-9]{1,7}$ ]] || { echo "PREFIX must be 2-8 lowercase letters or digits." >&2; exit 1; }
command -v terraform >/dev/null || { echo "terraform is not installed." >&2; exit 1; }
[ -f terraform/backend.hcl ] || { echo "Run scripts/bootstrap-state.sh and terraform apply first." >&2; exit 1; }

tf_out() { terraform -chdir=terraform output -raw "$1"; }
tf_json() { terraform -chdir=terraform output -json "$1"; }
LOADER_RG="$(tf_out resource_group)"
ACR="$(tf_out acr_name)"
JOB="$(tf_out loader_job)"
FUNC="$(tf_out trigger_function)"
INPUTS="$(tf_json pipeline_inputs)"
field() { python3 -c "import json,sys; print(json.load(sys.stdin)['$1'])" <<<"$INPUTS"; }
TARGETS="$(field targets)"
UPLOADERS="$(field data_uploader_object_ids)"
LOCATION="$(field location)"
FUNCTION_LOCATION="$(field function_location)"
backend() { sed -n "s/^$1 *= *\"\(.*\)\"/\1/p" terraform/backend.hcl; }
STATE_RG="$(backend resource_group_name)"
STATE_ACCOUNT="$(backend storage_account_name)"

SUB_ID="$(az account show --query id -o tsv)"
TENANT_ID="$(az account show --query tenantId -o tsv)"

echo "==> GitHub sign-in to Azure (OpenID Connect)"
APP_NAME="github-${PREFIX}-data-loader"
CLIENT_ID="$(az ad app list --display-name "$APP_NAME" --query '[0].appId' -o tsv)"
[ -n "$CLIENT_ID" ] || CLIENT_ID="$(az ad app create --display-name "$APP_NAME" --query appId -o tsv)"
az ad sp show --id "$CLIENT_ID" >/dev/null 2>&1 || az ad sp create --id "$CLIENT_ID" -o none
SP_ID="$(az ad sp show --id "$CLIENT_ID" --query id -o tsv)"

federate() {
  if [ "$(az ad app federated-credential list --id "$CLIENT_ID" --query "length([?name=='$1'])" -o tsv)" = "0" ]; then
    az ad app federated-credential create --id "$CLIENT_ID" -o none --parameters \
      "{\"name\":\"$1\",\"issuer\":\"https://token.actions.githubusercontent.com\",\"subject\":\"$2\",\"audiences\":[\"api://AzureADTokenExchange\"]}"
  fi
}
federate main "repo:${GITHUB_REPO}:ref:refs/heads/main"
federate pull-request "repo:${GITHUB_REPO}:pull_request"
federate production "repo:${GITHUB_REPO}:environment:production"

grant() {
  if [ "$(az role assignment list --assignee "$SP_ID" --role "$1" --scope "$2" --query 'length(@)' -o tsv)" = "0" ]; then
    az role assignment create --assignee-object-id "$SP_ID" --assignee-principal-type ServicePrincipal \
      --role "$1" --scope "$2" -o none
  fi
}
echo "==> Azure roles for the pipeline"
grant Owner "$(az group show -n "$LOADER_RG" --query id -o tsv)"   # Terraform creates role assignments here
grant "Storage Blob Data Contributor" "$(az storage account show -n "$STATE_ACCOUNT" -g "$STATE_RG" --query id -o tsv)"
grant Reader "$(az group show -n "$STATE_RG" --query id -o tsv)"
python3 -c "import json,sys; [print(t['cosmos_account_name'], t['resource_group_name']) for t in json.loads(sys.argv[1])]" "$TARGETS" |
while read -r account rg; do
  id="$(az cosmosdb show -n "$account" -g "$rg" --query id -o tsv)"
  grant "DocumentDB Account Contributor" "$id"            # Cosmos data-plane role assignments
  grant "Role Based Access Control Administrator" "$id"   # the loader's management role on the account
done

echo "==> GitHub environment, variables and branch protection"
GH_USER_ID="$(gh api user --jq .id)"
gh api -X PUT "repos/$GITHUB_REPO/environments/production" --input - >/dev/null <<JSON
{ "reviewers": [ { "type": "User", "id": $GH_USER_ID } ],
  "deployment_branch_policy": { "protected_branches": false, "custom_branch_policies": true } }
JSON
if ! gh api "repos/$GITHUB_REPO/environments/production/deployment-branch-policies" --jq '.branch_policies[].name' | grep -qx main; then
  gh api -X POST "repos/$GITHUB_REPO/environments/production/deployment-branch-policies" -f name=main -f type=branch >/dev/null
fi

setvar() { gh variable set "$1" -R "$GITHUB_REPO" -b "$2"; }
setvar AZURE_CLIENT_ID "$CLIENT_ID"
setvar AZURE_TENANT_ID "$TENANT_ID"
setvar AZURE_SUBSCRIPTION_ID "$SUB_ID"
setvar TFSTATE_RESOURCE_GROUP "$STATE_RG"
setvar TFSTATE_STORAGE_ACCOUNT "$STATE_ACCOUNT"
setvar TF_TARGETS "$TARGETS"
setvar TF_UPLOADERS "$UPLOADERS"
setvar TF_LOCATION "$LOCATION"
setvar TF_FUNCTION_LOCATION "$FUNCTION_LOCATION"
setvar LOADER_RESOURCE_GROUP "$LOADER_RG"
setvar ACR_NAME "$ACR"
setvar LOADER_JOB "$JOB"
setvar TRIGGER_FUNCTION "$FUNC"

gh api -X PUT "repos/$GITHUB_REPO/branches/main/protection" --input - >/dev/null <<'JSON'
{
  "required_status_checks": { "strict": true, "contexts": [ "Test", "Terraform plan" ] },
  "enforce_admins": true,
  "required_pull_request_reviews": { "required_approving_review_count": 0 },
  "restrictions": null,
  "allow_force_pushes": false,
  "allow_deletions": false
}
JSON
echo "Done. main is protected: open a pull request to change anything; merges deploy after your approval."
