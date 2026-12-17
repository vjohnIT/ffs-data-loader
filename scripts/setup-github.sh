#!/usr/bin/env bash
# One time, after your first local `terraform apply`: connect GitHub Actions to Azure and protect main.
#   gh auth login
#   GITHUB_REPO=<you>/ffs-data-loader bash scripts/setup-github.sh
#
# Needs: az login as Owner (or User Access Administrator) of the subscription (two custom roles are created at
# subscription level), gh auth login as the repo owner, terraform/backend.hcl and terraform init done.
#
# Creates two Entra apps with OpenID Connect sign-in (no Azure secrets in GitHub) and their Azure roles:
#   github-<prefix>-data-loader       changes Azure; only the approved 'production' job can sign in as it
#   github-<prefix>-data-loader-plan  read-only; pull requests and the plan on main sign in as it
# plus the 'production' environment (needs your approval), repository variables, the TFPLAN_PASSPHRASE secret that
# encrypts saved plans, and branch protection on main. Safe to run again: it brings an older setup up to date.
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
# GitHub starts each sign-in's subject with either repo:<owner>/<repo> or, when the repository uses immutable
# subjects, repo:<owner>@<owner id>/<repo>@<repo id>. Ask GitHub which, so the subjects Azure expects match.
OIDC_SUB="$(gh api "repos/$GITHUB_REPO/actions/oidc/customization/sub")"
oidc() { python3 -c "import json,sys; print(json.load(sys.stdin).get('$1', ''))" <<<"$OIDC_SUB"; }
[ "$(oidc use_default)" = "True" ] || {
  echo "This repository uses a custom OpenID Connect subject template; this script expects GitHub's default." >&2
  exit 1; }
SUBJECT_PREFIX="$(oidc sub_claim_prefix)"
[ -n "$SUBJECT_PREFIX" ] || SUBJECT_PREFIX="repo:${GITHUB_REPO}"
[[ "$SUBJECT_PREFIX" =~ ^repo:[A-Za-z0-9-]+(@[0-9]+)?/[A-Za-z0-9._-]+(@[0-9]+)?$ ]] || {
  echo "Unexpected OpenID Connect subject prefix from GitHub: $SUBJECT_PREFIX" >&2; exit 1; }
echo "Sign-in subjects start with: $SUBJECT_PREFIX"

app() {   # app <display name>  ->  prints its client id, creating the app and its service principal if needed
  local id
  id="$(az ad app list --display-name "$1" --query '[0].appId' -o tsv)"
  [ -n "$id" ] || id="$(az ad app create --display-name "$1" --query appId -o tsv)"
  az ad sp show --id "$id" >/dev/null 2>&1 || az ad sp create --id "$id" -o none
  echo "$id"
}
federate() {   # federate <client id> <credential name> <subject>: create it, or fix its subject if it changed
  local params current cid existing
  params="{\"name\":\"$2\",\"issuer\":\"https://token.actions.githubusercontent.com\",\"subject\":\"$3\",\"audiences\":[\"api://AzureADTokenExchange\"]}"
  # Azure allows one sign-in per subject: if one (perhaps added by hand) already has it, that one is enough
  existing="$(az ad app federated-credential list --id "$1" --query "[?subject=='$3'].name | [0]" -o tsv)"
  if [ -n "$existing" ]; then
    [ "$existing" = "$2" ] || echo "Sign-in '$2': subject already set up as '$existing'; keeping that one."
    return 0
  fi
  cid="$(az ad app federated-credential list --id "$1" --query "[?name=='$2'].id | [0]" -o tsv)"
  if [ -z "$cid" ]; then
    az ad app federated-credential create --id "$1" -o none --parameters "$params"
  else
    current="$(az ad app federated-credential show --id "$1" --federated-credential-id "$cid" --query subject -o tsv)"
    if [ "$current" != "$3" ]; then
      echo "Updating sign-in '$2': $current -> $3"
      az ad app federated-credential update --id "$1" --federated-credential-id "$cid" -o none --parameters "$params"
    fi
  fi
}
unfederate() {   # unfederate <client id> <credential name>   (removes a sign-in an older setup created)
  local cid
  cid="$(az ad app federated-credential list --id "$1" --query "[?name=='$2'].id | [0]" -o tsv)"
  [ -z "$cid" ] || az ad app federated-credential delete --id "$1" --federated-credential-id "$cid"
}

# Changes Azure: only the 'production' environment, which waits for your approval, may sign in as it.
CLIENT_ID="$(app "github-${PREFIX}-data-loader")"
SP_ID="$(az ad sp show --id "$CLIENT_ID" --query id -o tsv)"
federate "$CLIENT_ID" production "${SUBJECT_PREFIX}:environment:production"
unfederate "$CLIENT_ID" main           # older setups let any run on main, and any pull request,
unfederate "$CLIENT_ID" pull-request   # sign in as this app without an approval

# Read-only: pull requests and the plan on main.
PLAN_CLIENT_ID="$(app "github-${PREFIX}-data-loader-plan")"
PLAN_SP_ID="$(az ad sp show --id "$PLAN_CLIENT_ID" --query id -o tsv)"
federate "$PLAN_CLIENT_ID" main "${SUBJECT_PREFIX}:ref:refs/heads/main"
federate "$PLAN_CLIENT_ID" pull-request "${SUBJECT_PREFIX}:pull_request"

grant() {   # grant <principal id> <role> <scope> [<condition>]
  if [ "$(az role assignment list --assignee "$1" --role "$2" --scope "$3" --query 'length(@)' -o tsv)" = "0" ]; then
    local cond=()
    [ -z "${4:-}" ] || cond=(--condition "$4" --condition-version 2.0)
    az role assignment create --assignee-object-id "$1" --assignee-principal-type ServicePrincipal \
      --role "$2" --scope "$3" -o none "${cond[@]+"${cond[@]}"}"
  fi
}
revoke() {   # revoke <principal id> <role> <scope> [unconditioned]: remove the role (only its unconditioned grants)
  local filter="[]"
  [ -z "${4:-}" ] || filter="[?condition==null]"
  local ids=()
  while IFS= read -r line; do [ -n "$line" ] && ids+=("$line"); done < <(
    az role assignment list --assignee "$1" --role "$2" --scope "$3" --query "${filter}.id" -o tsv)
  [ "${#ids[@]}" -eq 0 ] || az role assignment delete --ids "${ids[@]}"
}
role() {   # role <name> <json actions>: create or update a custom role usable in this subscription
  local def
  def="{\"Name\":\"$1\",\"IsCustom\":true,\"Description\":\"$1 (ffs-data-loader pipeline)\",\"Actions\":$2,\"NotActions\":[],\"DataActions\":[],\"NotDataActions\":[],\"AssignableScopes\":[\"/subscriptions/$SUB_ID\"]}"
  if [ -z "$(az role definition list --custom-role-only true --name "$1" --query '[0].name' -o tsv)" ]; then
    az role definition create --role-definition "$def" -o none
  else
    az role definition update --role-definition "$def" -o none
  fi
}
role_id() { az role definition list --name "$1" --query '[0].name' -o tsv; }   # built-in role GUID by name

echo "==> Custom roles"
# Read everything, plus the list actions the azurerm provider calls when it refreshes these resources. Never add
# write or delete actions here. (Shared keys are off on both storage accounts, so listKeys returns unusable keys.)
PLAN_ROLE="${PREFIX} data loader Terraform plan"
role "$PLAN_ROLE" '[
  "*/read",
  "Microsoft.Web/sites/config/list/action",
  "Microsoft.OperationalInsights/workspaces/sharedKeys/action",
  "Microsoft.Storage/storageAccounts/listKeys/action",
  "Microsoft.App/jobs/listSecrets/action",
  "Microsoft.EventGrid/systemTopics/eventSubscriptions/getFullUrl/action",
  "Microsoft.EventGrid/systemTopics/eventSubscriptions/getDeliveryAttributes/action"
]'
COSMOS_ROLE="${PREFIX} data loader Cosmos role assigner"
role "$COSMOS_ROLE" '[
  "Microsoft.DocumentDB/databaseAccounts/read",
  "Microsoft.DocumentDB/databaseAccounts/sqlRoleDefinitions/read",
  "Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments/*"
]'
echo "Waiting 30s for new roles to apply..."; sleep 30

LOADER_RG_ID="$(az group show -n "$LOADER_RG" --query id -o tsv)"
STATE_RG_ID="$(az group show -n "$STATE_RG" --query id -o tsv)"
STATE_ACCOUNT_ID="$(az storage account show -n "$STATE_ACCOUNT" -g "$STATE_RG" --query id -o tsv)"
DATA_ACCOUNT_ID="$(az storage account show -n "$(tf_out storage_account)" -g "$LOADER_RG" --query id -o tsv)"

echo "==> Azure roles for the deploy identity"
grant "$SP_ID" Owner "$LOADER_RG_ID"   # Terraform creates role assignments and a custom role here
grant "$SP_ID" "Storage Blob Data Contributor" "$STATE_ACCOUNT_ID"
grant "$SP_ID" Reader "$STATE_RG_ID"

echo "==> Azure roles for the read-only plan identity"
grant "$PLAN_SP_ID" "$PLAN_ROLE" "$LOADER_RG_ID"
grant "$PLAN_SP_ID" "$PLAN_ROLE" "$STATE_RG_ID"
grant "$PLAN_SP_ID" "Storage Blob Data Reader" "$STATE_ACCOUNT_ID"
# Terraform reads the data storage account's blob and queue service settings through the data plane
grant "$PLAN_SP_ID" "Storage Blob Data Reader" "$DATA_ACCOUNT_ID"
grant "$PLAN_SP_ID" "Storage Queue Data Reader" "$DATA_ACCOUNT_ID"

# On the Cosmos accounts the deploy identity may manage data-plane role assignments, and may assign only
# 'Cosmos DB Operator' (the loader's management role) and remove only that or the older 'DocumentDB Account
# Contributor'. It can no longer read the account keys or grant itself other roles.
OPERATOR="$(role_id "Cosmos DB Operator")"
DOCDB_CONTRIBUTOR="$(role_id "DocumentDB Account Contributor")"
[ -n "$OPERATOR" ] && [ -n "$DOCDB_CONTRIBUTOR" ] || { echo "Couldn't look up the Cosmos role ids." >&2; exit 1; }
ONLY_LOADER_ROLE="((!(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})) OR (@Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {$OPERATOR})) AND ((!(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})) OR (@Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {$OPERATOR, $DOCDB_CONTRIBUTOR}))"
python3 -c "import json,sys; [print(t['cosmos_account_name'], t['resource_group_name']) for t in json.loads(sys.argv[1])]" "$TARGETS" |
while read -r account rg; do
  id="$(az cosmosdb show -n "$account" -g "$rg" --query id -o tsv)"
  echo "==> Cosmos account $account"
  revoke "$SP_ID" "DocumentDB Account Contributor" "$id"                         # older setups: could read keys
  revoke "$SP_ID" "Role Based Access Control Administrator" "$id" unconditioned  # older setups: any role
  grant "$SP_ID" "$COSMOS_ROLE" "$id"
  grant "$SP_ID" "Role Based Access Control Administrator" "$id" "$ONLY_LOADER_ROLE"
  grant "$PLAN_SP_ID" "$PLAN_ROLE" "$id"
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
setvar AZURE_PLAN_CLIENT_ID "$PLAN_CLIENT_ID"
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

# Encrypts the saved plan between the plan and the approved apply (a plan file holds every value unmasked)
if ! gh secret list -R "$GITHUB_REPO" --json name --jq '.[].name' | grep -qx TFPLAN_PASSPHRASE; then
  openssl rand -base64 48 | tr -d '\n' | gh secret set TFPLAN_PASSPHRASE -R "$GITHUB_REPO"
fi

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
