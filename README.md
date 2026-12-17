# FFS Data Loader

Loads the DHCS **Medi-Cal FFS provider listing** CSV into Azure Cosmos DB for the FFS Doctor Finder app,
with no downtime. Upload a file; it is checked, loaded into **staging**, checked again, then loaded into **prod**.

```
CSV ─► Storage (incoming/) ─► Event Grid ─► queue ─► trigger Function ─► Container Apps Job ─► Cosmos DB
       you upload it           BlobCreated   load-     Python, seconds:    Python, up to 2 h:     staging, then prod
       with az login           *.csv only    requests  starts one job run  check, load, switch
```

Infrastructure is **Terraform** (`terraform/`). The app (React + .NET) lives in its own repo and only reads the data.

## Repo layout

```
ffs_loader/          the load (Python): transform, validate, versioned Cosmos writes, staging→prod pipeline
  job.py             Container Apps Job entry point (BLOB_NAME = file to load)
  cli.py             same load by hand, e.g. into the local Cosmos emulator
function/            trigger Function: queue message → start a job run
tests/               pytest, offline (in-memory Cosmos stand-in)
Dockerfile           the job image
terraform/           all Azure resources (see below)
scripts/             bootstrap-state.sh, setup-github.sh
.github/workflows/   CI/CD: tests + plan on PRs; approved apply + release on main
```

## Azure resources (`terraform/`)

| File | Resources |
|---|---|
| `main.tf` | Resource group `rg-ffs-loader`, two managed identities (loader Job, trigger Function), storage account (`incoming`, `processed`, `failed`, `app-package`; versioning on; shared keys off), queue `load-requests`, upload access (write `incoming/`, read `processed/` and `failed/`) |
| `eventgrid.tf` | Storage system topic; subscription: `BlobCreated`, `incoming/…*.csv` → queue (managed identity delivery) |
| `function.tf` | Flex Consumption plan + Python 3.11 trigger Function |
| `job.tf` | Container Registry, Container Apps environment, Container Apps Job `caj-ffs-loader` (manual trigger, 1 CPU / 2 GiB, 2 h timeout, 1 retry), a custom role that lets the Function start runs of the Job but not change it |
| `cosmos.tf` | For each target Cosmos account: data-plane *Built-in Data Contributor* on the `ffs` database + *Cosmos DB Operator* (create/delete versioned containers; no key access) |
| `monitoring.tf` | Log Analytics + Application Insights |

No keys anywhere: the Function and the Job each use their own managed identity; GitHub signs in with OpenID
Connect; Terraform state is in Azure Storage with Entra ID auth. The Cosmos accounts are referenced by name, so their
keys are never read into the Terraform state.

## Who can change Azure

| GitHub runs as | When | Can |
|---|---|---|
| `github-ffs-data-loader-plan` | pull requests, the plan on `main` | read only (plan without a state lock) |
| `github-ffs-data-loader` | only the `production` job, after your approval | Owner of `rg-ffs-loader`; on each Cosmos account: manage data-plane role assignments, and assign only *Cosmos DB Operator* |

The plan is never printed with its values, and the saved plan is encrypted with the `TFPLAN_PASSPHRASE` secret
(created by `scripts/setup-github.sh`) between the plan and the approved apply.

## Contract with the app repo

The two repos share only this, in each Cosmos account's `ffs` database:

| Container | Written by | Content |
|---|---|---|
| `providers_YYYYMMDD` | loader | one document per provider + address (partition `/county`, spatial index on `/location`) |
| `places_YYYYMMDD` | loader | ZIP / city / county centre points (partition `/id`) |
| `meta`, item `active` | loader | `version`, `versionDisplay`, `providersContainer`, `placesContainer`, `providers`, `places`, `sourceFile`, `loadedAt`, `previousVersion` |
| `meta`, items `load-YYYYMMDD` | loader | history of each load: `status` loading / loaded / superseded |

The app reads `meta/active` (cached about a minute) and queries the containers it names. Change these field names only
in both repos together. The loader creates the database, `meta` and the versioned containers if they don't exist, so
it only needs the Cosmos **accounts** (created by the app repo) to exist.

## How a load works

1. Version from the file name: `medi-cal-ffs-provider-listing_12_01_26.csv` → `20261201`. Bad name → `failed/`. Names must be one plain file name at the root of `incoming/` (letters, digits, `. _ - ( )`, spaces); anything else is ignored and stays in `incoming/`.
2. File checks: required columns, ≥1,000 rows, ≥99% valid NPIs, ≥95% with coordinates.
3. Clean and merge: every column as text (keeps leading zeros), patient-facing types only, rows merged by NPI + address,
   ZIP/city/county centre points.
4. For each target in order (staging, prod):
   skip if this version or newer is live → refuse if providers changed more than 30% → write to **new** containers →
   check counts and a real distance search → switch `meta/active` → delete versions older than the previous one.
   If staging fails, prod is not touched. A newer version that went live meanwhile is never switched back.
5. File moves to `processed/` or `failed/` with `<file>.report.json`.

Users keep reading the old version until the switch, so there is no downtime. The previous version stays for rollback:
in Data Explorer edit `meta/active` to point back at it.

## First-time setup

Needs: Azure CLI, GitHub CLI, Terraform ≥ 1.9, Python 3.11, and the app repo's Cosmos accounts already created.

```bash
az login && gh auth login

# 1. Terraform state storage (writes terraform/backend.hcl)
bash scripts/bootstrap-state.sh

# 2. Your settings
cp terraform/terraform.tfvars.example terraform/terraform.tfvars
#    fill in subscription_id, the two Cosmos account names and resource groups,
#    and your object id:  az ad signed-in-user show --query id -o tsv

# 3. Create the Azure resources (about 10 minutes)
cd terraform
terraform init -backend-config=backend.hcl
terraform fmt -recursive          # the pipeline fails on unformatted files
terraform apply
cd ..

# 4. Push the repo (public, so environment approvals are free), then connect GitHub
gh repo create ffs-data-loader --public --source . --push
GITHUB_REPO=<you>/ffs-data-loader bash scripts/setup-github.sh
```

5. **First release.** Terraform created the Job with a placeholder image and the Function with no code. Open a pull
   request (any small change), merge it, and approve the **production** deployment in GitHub Actions. That builds the
   loader image, releases it to the Job and deploys the Function.
6. **Load the data:**
   ```bash
   az storage blob upload --auth-mode login --account-name $(terraform -chdir=terraform output -raw storage_account) \
     -c incoming -f data/medi-cal-ffs-provider-listing_11_02_26.csv
   ```
   New role assignments can take a few minutes to apply; if the first run fails with an authorization error, upload again.

### Upgrading a setup made before the two GitHub identities

Run `GITHUB_REPO=<you>/ffs-data-loader bash scripts/setup-github.sh` again **before** merging the change that
introduced them (signed in as subscription Owner). It creates the read-only plan identity, the `AZURE_PLAN_CLIENT_ID`
variable and the `TFPLAN_PASSPHRASE` secret, removes the old `main` and `pull-request` sign-ins from the deploy
identity, and swaps its Cosmos roles for the narrower ones.

## Every change after that

```
branch ─► pull request ─► Test (pytest, terraform fmt + validate) ─► Terraform plan (change counts in the run summary)
       ─► merge (only when both are green) ─► plan again ─► your approval ─► terraform apply
       ─► build image ffs-loader:<commit> ─► update the Job ─► deploy the Function
```

`main` is protected: no direct pushes, a PR is required, and checks must pass. The approval you give is for exactly
the plan made in that run.

The repository is public, so its Actions logs and run summaries are too. The run summary therefore shows only how
many resources the plan adds, changes, replaces and destroys, and `terraform apply` prints only its result line (or
its errors). It warns when anything would be replaced or destroyed; to see which resources, run the plan yourself
before approving:

```bash
cd terraform && terraform init -backend-config=backend.hcl && terraform plan
```

## Watching and troubleshooting

```bash
az containerapp job execution list -g rg-ffs-loader -n caj-ffs-loader -o table      # runs and their status
az storage blob list --auth-mode login --account-name <storage> -c failed -o table   # rejected files + reports
```

Each run's logs: Azure portal → Container Apps Job → Execution history → Logs. The Function's logs are in Application
Insights `appi-ffs-loader-…`. The app's Admin tab shows the live version, load time, source file and rollback version.

| Situation | What happens |
|---|---|
| Same file uploaded twice | Second run skips: version already live |
| Provider count changes >30% | Refused, old data stays. If real: `az containerapp job update … --set-env-vars MAX_CHANGE=0.5`, upload again (or set `max_change` in Terraform) |
| Network error mid-load | Job retries once; file stays in `incoming/` with a report in `failed/` |
| Staging fails | Prod untouched |
| File over `MAX_FILE_MB` (1024) or not a readable UTF-8 CSV | Refused before loading; report in `failed/` |

## Local development

```bash
pip install -r requirements-dev.txt
python -m pytest
COSMOS_KEY=<emulator key> python -m ffs_loader.cli data/<file>.csv --env local --endpoint https://localhost:8081/ --emulator
```

## Not yet verified

This Terraform has not been applied: it was syntax-checked only. Expect to fix small provider-version details on the
first `terraform plan`. The Flex Consumption plan isn't in every region; set `function_location` if the plan says so.
