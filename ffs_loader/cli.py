"""Load a file by hand (for example into the local Cosmos emulator), using the same code as the Azure Function.

    # Local emulator (key auth; the key comes from COSMOS_KEY so it isn't visible in the process list)
    COSMOS_KEY=<emulator key> python -m ffs_loader.cli data/medi-cal-ffs-provider-listing_11_02_26.csv \\
        --env local --endpoint https://localhost:8081/ --emulator

    # An Azure environment (az login; needs the account, resource group and subscription to create containers)
    python -m ffs_loader.cli data/medi-cal-ffs-provider-listing_11_02_26.csv --env staging \\
        --endpoint https://cosmos-ffs-stg-xxxxx.documents.azure.com:443/ \\
        --account cosmos-ffs-stg-xxxxx --resource-group rg-ffs-staging --subscription <id>

Normally you don't need this: upload the file to the storage account and the loader job runs.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from urllib.parse import urlparse

from .cosmos_target import CosmosTarget, TargetSettings
from .pipeline import load_file

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


async def _main(a: argparse.Namespace) -> int:
    credential = mgmt = None
    settings = TargetSettings(a.env, a.endpoint, a.account, a.resource_group, a.subscription, a.key or "",
                              emulator=a.emulator)
    if not a.key:
        from azure.identity.aio import DefaultAzureCredential
        from azure.mgmt.cosmosdb.aio import CosmosDBManagementClient
        credential = DefaultAzureCredential()
        mgmt = CosmosDBManagementClient(credential, a.subscription)
    target = CosmosTarget(settings, credential, mgmt)
    try:
        result = await load_file(a.csv, os.path.basename(a.csv), [target], a.max_change)
    finally:
        await target.close()
        if mgmt:
            await mgmt.close()
        if credential:
            await credential.close()
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.ok else 1


def main() -> None:
    p = argparse.ArgumentParser(description="Load a DHCS FFS provider CSV into Cosmos DB")
    p.add_argument("csv")
    p.add_argument("--env", default="local")
    p.add_argument("--endpoint", required=True)
    p.add_argument("--key", default=os.environ.get("COSMOS_KEY", ""),
                   help="emulator key (better: set COSMOS_KEY); omit to use az login")
    p.add_argument("--account", default="")
    p.add_argument("--resource-group", default="")
    p.add_argument("--subscription", default="")
    p.add_argument("--max-change", type=float, default=0.30)
    p.add_argument("--emulator", action="store_true", help="local Cosmos emulator (accepts its self-signed certificate)")
    a = p.parse_args()
    if not a.key and not (a.account and a.resource_group and a.subscription):
        p.error("without --key, also pass --account, --resource-group and --subscription")
    if a.emulator and urlparse(a.endpoint).hostname not in LOCAL_HOSTS:
        p.error("--emulator turns off certificate checks, so it is only allowed for a localhost endpoint")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    sys.exit(asyncio.run(_main(a)))


if __name__ == "__main__":
    main()
