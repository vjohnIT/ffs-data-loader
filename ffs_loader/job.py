"""Container Apps Job entry point: load one uploaded DHCS file into staging, then prod.

Started by the trigger Function with BLOB_NAME set to the file in the storage account's `incoming` container.
No time limit applies here, unlike a Function.

    python -m ffs_loader.job          (BLOB_NAME and the settings below come from the environment)

Settings (set on the Job by terraform/job.tf):
  BLOB_NAME                         file to load, e.g. medi-cal-ffs-provider-listing_12_01_26.csv
  STORAGE_BLOB_URI                  https://<account>.blob.core.windows.net/
  AZURE_CLIENT_ID                   the loader's managed identity
  AZURE_SUBSCRIPTION_ID
  TARGET_ENVS = staging,prod        loaded in this order; prod is skipped if staging fails
  <ENV>_COSMOS_ENDPOINT, <ENV>_COSMOS_ACCOUNT, <ENV>_RESOURCE_GROUP
  MAX_CHANGE = 0.30
  MAX_FILE_MB = 1024                largest upload accepted; a bigger file is not read (report in failed/)

Exit code 0 = loaded or nothing to do; 1 = failed (see failed/<file>.report.json).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile

from .cosmos_target import CosmosTarget, TargetSettings
from .pipeline import load_file
from .validate import ValidationFailed
from .versioning import BadFileName, check_blob_name

log = logging.getLogger("ffs_loader")
DEFAULT_MAX_FILE_MB = 1024


def max_file_bytes() -> int:
    return int(float(os.environ.get("MAX_FILE_MB", DEFAULT_MAX_FILE_MB)) * 1024 * 1024)


def envs() -> list[str]:
    return [e.strip() for e in os.environ.get("TARGET_ENVS", "staging,prod").split(",") if e.strip()]


def target_settings(env: str) -> TargetSettings:
    p = env.upper()
    return TargetSettings(
        env=env,
        endpoint=os.environ[f"{p}_COSMOS_ENDPOINT"],
        account_name=os.environ[f"{p}_COSMOS_ACCOUNT"],
        resource_group=os.environ[f"{p}_RESOURCE_GROUP"],
        subscription_id=os.environ["AZURE_SUBSCRIPTION_ID"],
    )


async def run(blob_name: str) -> int:
    from azure.core.exceptions import ResourceNotFoundError
    from azure.identity.aio import DefaultAzureCredential
    from azure.mgmt.cosmosdb.aio import CosmosDBManagementClient
    from azure.storage.blob.aio import BlobServiceClient

    credential = DefaultAzureCredential()
    blobs = BlobServiceClient(os.environ["STORAGE_BLOB_URI"], credential=credential)
    mgmt = CosmosDBManagementClient(credential, os.environ["AZURE_SUBSCRIPTION_ID"])
    targets: list[CosmosTarget] = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "input.csv")   # never build a local path from the uploaded name
            try:
                stream = await blobs.get_blob_client("incoming", blob_name).download_blob()
            except ResourceNotFoundError:
                log.info("incoming/%s is gone (already handled by another run); nothing to do", blob_name)
                return 0
            limit = max_file_bytes()
            if stream.size > limit:
                msg = f"The file is {stream.size:,} bytes; the limit is {limit:,} (MAX_FILE_MB)."
                log.error("Rejected %s: %s", blob_name, msg)
                # Not downloaded: the file stays in incoming/ for someone to remove; the report says why
                await write_report(blobs, "failed", blob_name, {"fileName": blob_name, "ok": False, "error": msg})
                return 1
            with open(path, "wb") as f:
                await stream.readinto(f)
            log.info("Downloaded incoming/%s", blob_name)

            targets = [CosmosTarget(target_settings(e), credential, mgmt) for e in envs()]
            try:
                result = await load_file(path, blob_name, targets, float(os.environ.get("MAX_CHANGE", "0.30")))
            except (BadFileName, ValidationFailed) as e:          # the file itself is unusable
                log.error("Rejected %s: %s", blob_name, e)
                await finish(blobs, blob_name, path, "failed", {"fileName": blob_name, "ok": False, "error": str(e)})
                return 1

            report = result.to_dict()
            log.info("Result for %s: %s", blob_name, json.dumps(report))
            if result.ok:
                await finish(blobs, blob_name, path, "processed", report)
                return 0
            if result.retryable:
                # Leave the file in incoming/ so a retry (automatic, or `az containerapp job start`) can pick it up
                await write_report(blobs, "failed", blob_name, report)
                return 1
            await finish(blobs, blob_name, path, "failed", report)
            return 1
    finally:
        for t in targets:
            await t.close()
        await mgmt.close()
        await blobs.close()
        await credential.close()


async def write_report(blobs, folder: str, blob_name: str, report: dict) -> None:
    await blobs.get_blob_client(folder, blob_name + ".report.json").upload_blob(
        json.dumps(report, indent=2).encode("utf-8"), overwrite=True)


async def finish(blobs, blob_name: str, local_path: str, outcome: str, report: dict) -> None:
    """Move the file to processed/ or failed/ and write a JSON report next to it."""
    with open(local_path, "rb") as f:
        await blobs.get_blob_client(outcome, blob_name).upload_blob(f, overwrite=True)
    await write_report(blobs, outcome, blob_name, report)
    await blobs.get_blob_client("incoming", blob_name).delete_blob()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    for noisy in ("azure.core.pipeline.policies.http_logging_policy", "azure.identity"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    blob_name = os.environ.get("BLOB_NAME", "").strip()
    if not blob_name:
        log.error("BLOB_NAME is not set; the trigger Function sets it when it starts this job.")
        sys.exit(2)
    try:
        check_blob_name(blob_name)   # the Function checks too; this job may also be started by hand
    except BadFileName as e:
        log.error("%s", e)
        sys.exit(2)
    sys.exit(asyncio.run(run(blob_name)))


if __name__ == "__main__":
    main()
