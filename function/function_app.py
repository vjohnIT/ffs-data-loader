"""Trigger Function: when a DHCS file lands in the storage account's `incoming` container, start the loader
Container Apps Job for that file. The Function finishes in seconds; the Job does the long load with no time limit.

Upload -> Event Grid (BlobCreated, *.csv in incoming/) -> storage queue `load-requests` -> this Function
       -> Container Apps Job execution (BLOB_NAME=<file>) -> staging, then prod

Settings (set by terraform/function.tf):
  LoadStorage__queueServiceUri, LoadStorage__credential, LoadStorage__clientId   queue connection (managed identity)
  AZURE_CLIENT_ID          the loader's managed identity
  AZURE_SUBSCRIPTION_ID
  LOADER_JOB_NAME, LOADER_JOB_RESOURCE_GROUP
"""
from __future__ import annotations

import json
import logging
import os
import re

import azure.functions as func
from azure.identity.aio import DefaultAzureCredential
from azure.mgmt.appcontainers.aio import ContainerAppsAPIClient

app = func.FunctionApp()
log = logging.getLogger("ffs_trigger")
_SUBJECT = re.compile(r"^/blobServices/default/containers/([^/]+)/blobs/(.+)$")


def blob_from_event(event: dict) -> str | None:
    """The file name to load, or None if this event isn't a new .csv in incoming/."""
    if event.get("eventType") != "Microsoft.Storage.BlobCreated":
        return None
    m = _SUBJECT.match(event.get("subject", ""))
    if not m or m.group(1) != "incoming" or not m.group(2).lower().endswith(".csv"):
        return None
    return m.group(2)


def execution_template(job, blob_name: str) -> dict:
    """The Job's own container with BLOB_NAME added. An execution template replaces the container settings,
    so every existing setting is copied over."""
    c = job.template.containers[0]
    env = [{"name": e.name, **({"secretRef": e.secret_ref} if e.secret_ref else {"value": e.value or ""})}
           for e in (c.env or []) if e.name != "BLOB_NAME"]
    env.append({"name": "BLOB_NAME", "value": blob_name})
    container = {"name": c.name, "image": c.image, "env": env}
    if c.resources:
        container["resources"] = {"cpu": c.resources.cpu, "memory": c.resources.memory}
    return {"containers": [container]}


@app.queue_trigger(arg_name="msg", queue_name="load-requests", connection="LoadStorage")
async def start_loader_job(msg: func.QueueMessage) -> None:
    event = json.loads(msg.get_body().decode("utf-8"))
    if isinstance(event, list):
        event = event[0]
    blob_name = blob_from_event(event)
    if not blob_name:
        log.info("Ignoring event %s %s", event.get("eventType"), event.get("subject"))
        return

    rg, job_name = os.environ["LOADER_JOB_RESOURCE_GROUP"], os.environ["LOADER_JOB_NAME"]
    async with DefaultAzureCredential() as credential, \
            ContainerAppsAPIClient(credential, os.environ["AZURE_SUBSCRIPTION_ID"]) as client:
        job = await client.jobs.get(rg, job_name)
        poller = await client.jobs.begin_start(rg, job_name, template=execution_template(job, blob_name))
        execution = await poller.result()
    log.info("Started loader job %s for incoming/%s", getattr(execution, "name", "?"), blob_name)
