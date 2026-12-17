"""Load one DHCS file into each environment in order (staging first, then prod), without downtime.

For each environment:
  1. skip if this version (or newer) is already live
  2. refuse if the provider count changed more than MAX_CHANGE from the live version
  3. write into new containers for this version (users still read the old ones)
  4. check: document counts match, a real distance search returns rows
  5. switch meta/active to the new version (instant; the app picks it up within a minute)
  6. delete versions older than the previous one (the previous one stays for rollback)
If staging fails, prod is not touched.
"""
from __future__ import annotations

import csv
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Iterable, Iterator, Sequence

from .cosmos_target import Target
from .transform import merge
from .validate import ValidationFailed, check_change, check_columns, check_rows, DEFAULT_MAX_CHANGE
from .versioning import check_blob_name, display, is_newer, version_from_name

log = logging.getLogger("ffs_loader")

# Limits that keep a malformed or hostile upload from exhausting the job's memory. The DHCS file is well under these.
MAX_ROWS = 2_000_000
MAX_FIELD_CHARS = 64 * 1024     # csv's default is 128 KiB per field; no real DHCS value comes close
MAX_ERROR_CHARS = 500           # error text kept in reports and meta


@dataclass
class EnvResult:
    env: str
    status: str          # loaded | skipped | failed
    version: str
    message: str
    providers: int = 0
    places: int = 0
    retryable: bool = False   # True for errors like network timeouts; False for bad data


@dataclass
class FileResult:
    file_name: str
    version: str
    rows: int
    results: list[EnvResult]

    @property
    def ok(self) -> bool:
        return all(r.status in ("loaded", "skipped") for r in self.results)

    @property
    def retryable(self) -> bool:
        return any(r.status == "failed" and r.retryable for r in self.results)

    def to_dict(self) -> dict:
        return {"fileName": self.file_name, "version": self.version, "versionDisplay": display(self.version),
                "rows": self.rows, "ok": self.ok,
                "results": [asdict(r) for r in self.results]}


async def load_file(path: str, file_name: str, targets: Sequence[Target],
                    max_change: float = DEFAULT_MAX_CHANGE) -> FileResult:
    check_blob_name(file_name)                   # raises BadFileName
    version = version_from_name(file_name)       # raises BadFileName
    log.info("Reading %s (version %s)", file_name, display(version))
    csv.field_size_limit(MAX_FIELD_CHARS)
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:   # the DHCS file has a byte-order mark
            reader = csv.DictReader(f)
            check_columns(reader.fieldnames)
            merged = merge(_limited(reader, MAX_ROWS))
    except (csv.Error, UnicodeDecodeError) as e:   # unreadable file: reject it, don't crash and retry
        raise ValidationFailed(f"The file is not a readable UTF-8 CSV: {_short(e)}") from e
    check_rows(merged.stats)
    s = merged.stats
    log.info("%s rows -> %s providers, %s places (%s skipped)",
             f"{s.rows:,}", f"{s.providers:,}", f"{s.places:,}", f"{s.skipped:,}")

    results: list[EnvResult] = []
    for target in targets:
        try:
            results.append(await _load_env(target, version, file_name, merged.providers, merged.places, max_change))
        except Exception as e:   # stop here: later environments (prod) are not touched
            log.exception("[%s] load failed", target.env)
            results.append(EnvResult(target.env, "failed", version, _short(e),
                                     retryable=not isinstance(e, ValidationFailed)))
            for later in targets[len(results):]:
                results.append(EnvResult(later.env, "skipped", version,
                                         f"Not loaded because {target.env} failed."))
            break
    return FileResult(file_name, version, s.rows, results)


async def _load_env(t: Target, version: str, file_name: str, providers: list[dict], places: list[dict],
                    max_change: float) -> EnvResult:
    active = await t.get_active()
    live = active.get("version") if active else None
    if not is_newer(version, live):
        msg = f"Version {display(version)} is not newer than the live version {display(live)}; nothing to do."
        log.info("[%s] %s", t.env, msg)
        return EnvResult(t.env, "skipped", version, msg)

    check_change(len(providers), active.get("providers") if active else None, max_change)

    started = _now()
    await t.record({"id": f"load-{version}", "type": "load", "version": version, "status": "loading",
                    "sourceFile": file_name, "startedAt": started})
    providers_c, places_c = await t.create_containers(version)
    await t.write(places_c, places)
    await t.write(providers_c, providers)

    n_providers, n_places = await t.count(providers_c), await t.count(places_c)
    if n_providers != len(providers) or n_places != len(places):
        raise ValidationFailed(f"Counts don't match after loading: providers {n_providers:,}/{len(providers):,}, "
                               f"places {n_places:,}/{len(places):,}.")
    if await t.sample_search(providers_c, places) == 0:
        raise ValidationFailed("A test distance search on the new data returned no providers.")

    # Another upload may have gone live while this one was loading: never switch back to an older version
    latest = await t.get_active()
    if latest and not is_newer(version, latest.get("version")):
        msg = f"Version {display(latest['version'])} went live while this load ran; {display(version)} was not switched."
        log.warning("[%s] %s", t.env, msg)
        await t.record({"id": f"load-{version}", "type": "load", "version": version, "status": "superseded",
                        "sourceFile": file_name, "startedAt": started, "finishedAt": _now()})
        return EnvResult(t.env, "skipped", version, msg, n_providers, n_places)

    await t.switch({
        "version": version,
        "versionDisplay": display(version),
        "providersContainer": providers_c,
        "placesContainer": places_c,
        "providers": n_providers,
        "places": n_places,
        "sourceFile": file_name,
        "loadedAt": _now(),
        "previousVersion": live,
    })
    await t.record({"id": f"load-{version}", "type": "load", "version": version, "status": "loaded",
                    "sourceFile": file_name, "startedAt": started, "finishedAt": _now(),
                    "providers": n_providers, "places": n_places})

    removed = await t.cleanup({version} | ({live} if live else set()))
    msg = f"Version {display(version)} is live with {n_providers:,} providers."
    if removed:
        msg += f" Removed old containers: {', '.join(removed)}."
    log.info("[%s] %s", t.env, msg)
    return EnvResult(t.env, "loaded", version, msg, n_providers, n_places)


def _limited(rows: Iterable[dict], max_rows: int) -> Iterator[dict]:
    for i, r in enumerate(rows, 1):
        if i > max_rows:
            raise ValidationFailed(f"The file has more than {max_rows:,} rows.")
        yield r


def _short(e: BaseException) -> str:
    """Error text for reports: the type and the first part of the message (SDK errors can be long)."""
    text = str(e) if isinstance(e, ValidationFailed) else f"{type(e).__name__}: {e}"
    return text if len(text) <= MAX_ERROR_CHARS else text[:MAX_ERROR_CHARS] + "..."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
