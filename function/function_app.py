"""Trigger Function: when a DHCS file lands in the storage account's `incoming` container, start the loader
Container Apps Job for that file. The Function finishes in seconds; the Job does the long load with no time limit.

Upload -> Event Grid (BlobCreated, *.csv in incoming/) -> storage queue `load-requests` -> this Function
       -> Container Apps Job execution (BLOB_NAME=<file>) -> staging, then prod

Settings (set by terraform/function.tf):
  LoadStorage__queueServiceUri, LoadStorage__credential, LoadStorage__clientId   queue connection (managed identity)
  AZURE_CLIENT_ID          the loader's managed identity
  AZURE_SUBSCRIPTION_ID
  LOADER_JOB_NAME, LOADER_JOB_RESOURCE_GROUP
  SOURCE_STORAGE_ACCOUNT_ID  the storage account whose events are trusted (Event Grid `topic`)

Anything else that can write to the queue could put a message on it, so a message is used only if it is one
Event Grid BlobCreated event from SOURCE_STORAGE_ACCOUNT_ID for a plain .csv name at the root of incoming/.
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
# Same rule as ffs_loader.versioning.check_blob_name (the job checks again): one segment, plain characters, .csv
_SAFE_BLOB_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._() -]{0,199}\.csv$", re.IGNORECASE)
MAX_MESSAGE_BYTES = 64 * 1024


def parse_message(body: bytes) -> dict | None:
    """The single Event Grid event in a queue message, or None if the message isn't one."""
    if len(body) > MAX_MESSAGE_BYTES:
        return None
    try:
        event = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if isinstance(event, list):
        event = event[0] if len(event) == 1 else None
    return event if isinstance(event, dict) else None


def blob_from_event(event: dict, source_account_id: str | None) -> str | None:
    """The file name to load, or None if this event isn't a new, safely named .csv in our incoming/."""
    if event.get("eventType") != "Microsoft.Storage.BlobCreated":
        return None
    topic = event.get("topic")
    if not source_account_id or not isinstance(topic, str) or topic.lower() != source_account_id.lower():
        return None
    subject = event.get("subject")
    m = _SUBJECT.match(subject) if isinstance(subject, str) else None
    if not m or m.group(1) != "incoming":
        return None
    name = m.group(2)
    if not _SAFE_BLOB_NAME.match(name) or ".." in name:
        return None
    return name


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
    event = parse_message(msg.get_body())
    if event is None:
        log.warning("Ignoring queue message %s: not a single Event Grid event", msg.id)
        return
    blob_name = blob_from_event(event, os.environ.get("SOURCE_STORAGE_ACCOUNT_ID"))
    if not blob_name:
        # %r keeps newlines or other control characters in a crafted subject from forging log lines
        log.warning("Ignoring event %r: type %r, subject %r, topic %r",
                    str(event.get("id"))[:100], str(event.get("eventType"))[:100],
                    str(event.get("subject"))[:300], str(event.get("topic"))[:300])
        return

    rg, job_name = os.environ["LOADER_JOB_RESOURCE_GROUP"], os.environ["LOADER_JOB_NAME"]
    async with DefaultAzureCredential() as credential, \
            ContainerAppsAPIClient(credential, os.environ["AZURE_SUBSCRIPTION_ID"]) as client:
        job = await client.jobs.get(rg, job_name)
        poller = await client.jobs.begin_start(rg, job_name, template=execution_template(job, blob_name))
        execution = await poller.result()
    log.info("Started loader job %s for incoming/%s", getattr(execution, "name", "?"), blob_name)
