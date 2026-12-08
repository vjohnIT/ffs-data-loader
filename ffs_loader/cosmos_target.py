"""One Cosmos DB account (staging or prod) as a load target.

Blue/green: each file version is written to its own containers (providers_YYYYMMDD, places_YYYYMMDD).
Users keep reading the current version until the small `meta/active` record is switched at the end.

In Azure the account accepts Microsoft Entra ID only, and creating containers is a management (ARM) operation,
so containers are created with azure-mgmt-cosmosdb. Locally (Cosmos emulator, key auth) they are created directly.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Iterable, Protocol

from azure.cosmos import PartitionKey
from azure.cosmos.aio import CosmosClient
from azure.cosmos.exceptions import CosmosResourceNotFoundError

from .versioning import container_names

log = logging.getLogger("ffs_loader")

DATABASE = "ffs"
META_CONTAINER = "meta"
PROVIDER_INDEXING = {
    "indexingMode": "consistent",
    "includedPaths": [{"path": "/*"}],
    "excludedPaths": [{"path": "/specialties/*"}, {"path": "/website/?"}, {"path": '/"_etag"/?'}],
    "spatialIndexes": [{"path": "/location/?", "types": ["Point"]}],
}
METERS_PER_MILE = 1609.344


class Target(Protocol):
    env: str

    async def get_active(self) -> dict | None: ...
    async def create_containers(self, version: str) -> tuple[str, str]: ...
    async def write(self, container: str, docs: list[dict]) -> None: ...
    async def count(self, container: str) -> int: ...
    async def sample_search(self, providers_container: str, places: list[dict]) -> int: ...
    async def switch(self, active: dict) -> None: ...
    async def record(self, doc: dict) -> None: ...
    async def cleanup(self, keep_versions: set[str]) -> list[str]: ...
    async def close(self) -> None: ...


@dataclass
class TargetSettings:
    env: str
    endpoint: str
    account_name: str = ""
    resource_group: str = ""
    subscription_id: str = ""
    key: str = ""                  # only for the local emulator
    emulator: bool = False         # local emulator uses a self-signed certificate
    database: str = DATABASE
    concurrency: int = 48


class CosmosTarget:
    def __init__(self, settings: TargetSettings, credential: Any | None = None, mgmt_client: Any | None = None):
        self.env = settings.env
        self.s = settings
        extra = {"connection_verify": False} if settings.emulator else {}
        self._client = CosmosClient(settings.endpoint, credential=settings.key or credential, **extra)
        self._db = self._client.get_database_client(settings.database)
        self._mgmt = mgmt_client   # azure.mgmt.cosmosdb.aio.CosmosDBManagementClient, None in key mode
        self._meta_ready = False

    async def close(self) -> None:
        await self._client.close()

    # ------------------------------------------------------------ meta
    async def _meta(self):
        if self.s.key:   # local emulator: allowed to create on the fly
            await self._client.create_database_if_not_exists(self.s.database)
            return await self._db.create_container_if_not_exists(META_CONTAINER, partition_key=PartitionKey("/id"))
        if not self._meta_ready:   # Azure: create the database and meta (management API) if missing
            await self._ensure_database()
            await self._create(META_CONTAINER, "/id", None)
            self._meta_ready = True
        return self._db.get_container_client(META_CONTAINER)

    async def get_active(self) -> dict | None:
        meta = await self._meta()
        try:
            return await meta.read_item("active", partition_key="active")
        except CosmosResourceNotFoundError:
            return None

    async def switch(self, active: dict) -> None:
        meta = await self._meta()
        await meta.upsert_item({**active, "id": "active"})

    async def record(self, doc: dict) -> None:
        meta = await self._meta()
        await meta.upsert_item(doc)

    # ------------------------------------------------------------ containers
    async def create_containers(self, version: str) -> tuple[str, str]:
        providers, places = container_names(version)
        await self._create(providers, "/county", PROVIDER_INDEXING)
        await self._create(places, "/id", None)
        return providers, places

    async def _create(self, name: str, partition_path: str, indexing: dict | None) -> None:
        if self._mgmt is None:
            await self._db.create_container_if_not_exists(name, partition_key=PartitionKey(partition_path),
                                                          indexing_policy=indexing)
            return
        if name == META_CONTAINER:
            try:   # never re-PUT an existing meta container
                await self._mgmt.sql_resources.get_sql_container(
                    self.s.resource_group, self.s.account_name, self.s.database, name)
                return
            except Exception:   # not found -> create below
                pass
        resource: dict[str, Any] = {"id": name, "partitionKey": {"paths": [partition_path], "kind": "Hash"}}
        if indexing:
            resource["indexingPolicy"] = indexing
        poller = await self._mgmt.sql_resources.begin_create_update_sql_container(
            self.s.resource_group, self.s.account_name, self.s.database, name,
            {"properties": {"resource": resource, "options": {}}})
        await poller.result()

    async def _ensure_database(self) -> None:
        try:
            await self._mgmt.sql_resources.get_sql_database(self.s.resource_group, self.s.account_name, self.s.database)
        except Exception:   # not found
            poller = await self._mgmt.sql_resources.begin_create_update_sql_database(
                self.s.resource_group, self.s.account_name, self.s.database,
                {"properties": {"resource": {"id": self.s.database}, "options": {}}})
            await poller.result()

    async def _delete(self, name: str) -> None:
        if self._mgmt is None:
            await self._db.delete_container(name)
            return
        poller = await self._mgmt.sql_resources.begin_delete_sql_container(
            self.s.resource_group, self.s.account_name, self.s.database, name)
        await poller.result()

    async def cleanup(self, keep_versions: set[str]) -> list[str]:
        """Delete versioned containers that are not in keep_versions. Never touches meta."""
        removed = []
        async for c in self._db.list_containers():
            name = c["id"]
            prefix, _, version = name.partition("_")
            if prefix in ("providers", "places") and version.isdigit() and version not in keep_versions:
                await self._delete(name)
                removed.append(name)
        return removed

    # ------------------------------------------------------------ data
    async def write(self, container: str, docs: list[dict]) -> None:
        c = self._db.get_container_client(container)
        sem = asyncio.Semaphore(self.s.concurrency)

        async def one(doc: dict) -> None:
            async with sem:
                await c.upsert_item(doc)   # the SDK retries 429 (throttling) automatically

        done = 0
        for chunk in _chunks(docs, 2_000):
            await asyncio.gather(*(one(d) for d in chunk))
            done += len(chunk)
            log.info("[%s] %s: %s / %s written", self.env, container, f"{done:,}", f"{len(docs):,}")

    async def count(self, container: str) -> int:
        c = self._db.get_container_client(container)
        total = 0
        async for n in c.query_items("SELECT VALUE COUNT(1) FROM c"):
            total += n
        return total

    async def sample_search(self, providers_container: str, places: list[dict]) -> int:
        """A real spatial query against the new data, around the place with the most providers' county."""
        if not places:
            return 0
        sample = next((p for p in places if p["id"].startswith("county:")), places[0])
        c = self._db.get_container_client(providers_container)
        query = "SELECT VALUE COUNT(1) FROM c WHERE ST_DISTANCE(c.location, @pt) <= @m"
        params = [{"name": "@pt", "value": {"type": "Point", "coordinates": [sample["longitude"], sample["latitude"]]}},
                  {"name": "@m", "value": 25 * METERS_PER_MILE}]
        total = 0
        async for n in c.query_items(query, parameters=params):
            total += n
        return total


def _chunks(items: list[dict], size: int) -> Iterable[list[dict]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]
