"""The data version comes from the date in the DHCS file name, e.g.
medi-cal-ffs-provider-listing_11_02_26.csv -> "20261102"."""
from __future__ import annotations

import re
from datetime import date

_DATE_IN_NAME = re.compile(r"(\d{1,2})_(\d{1,2})_(\d{4}|\d{2})\.csv$", re.IGNORECASE)


# An uploaded file name: one path segment, plain characters, ending in .csv. No folders, "..", backslashes or
# control characters, so the name is safe to log, to use in blob paths (processed/<name>) and in meta records.
_SAFE_BLOB_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._() -]{0,199}\.csv$", re.IGNORECASE)


class BadFileName(ValueError):
    pass


def check_blob_name(name: str) -> str:
    """Return name if it is a safe upload name for incoming/, else raise BadFileName."""
    if not isinstance(name, str) or not _SAFE_BLOB_NAME.match(name) or ".." in name:
        raise BadFileName(f"Unsafe or unexpected file name {name!r:.120}. "
                          "Upload a single .csv (letters, digits, . _ - ( ) and spaces) to the root of incoming/.")
    return name


def version_from_name(file_name: str) -> str:
    """'..._MM_DD_YY.csv' or '..._MM_DD_YYYY.csv' -> 'YYYYMMDD'."""
    m = _DATE_IN_NAME.search(file_name.rsplit("/", 1)[-1])
    if not m:
        raise BadFileName(
            f"Can't read a date from '{file_name}'. Name the file like medi-cal-ffs-provider-listing_MM_DD_YY.csv")
    month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if year < 100:
        year += 2000
    try:
        return date(year, month, day).strftime("%Y%m%d")
    except ValueError as e:
        raise BadFileName(f"'{file_name}' has an impossible date: {e}") from e


def display(version: str) -> str:
    """'20261102' -> '11/02/2026'."""
    return f"{version[4:6]}/{version[6:8]}/{version[0:4]}"


def is_newer(candidate: str, current: str | None) -> bool:
    return current is None or candidate > current


def container_names(version: str) -> tuple[str, str]:
    return f"providers_{version}", f"places_{version}"


def blob_name_from_subject(subject: str) -> tuple[str, str]:
    """Event Grid subject '/blobServices/default/containers/incoming/blobs/a/b.csv' -> ('incoming', 'a/b.csv')."""
    m = re.match(r"^/blobServices/default/containers/([^/]+)/blobs/(.+)$", subject)
    if not m:
        raise ValueError(f"Not a blob event subject: {subject}")
    return m.group(1), m.group(2)
