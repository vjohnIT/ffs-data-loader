"""Checks that stop a bad file before it reaches users. Any failure leaves the current data in place."""
from __future__ import annotations

from .transform import MergeStats

REQUIRED_COLUMNS = (
    "NPI", "NPI_Type", "Legal_Name", "FI_Provider_Type", "FI_Provider_Specialty", "FI_Provider_Specialty_CD",
    "Address", "City", "ZIP", "County", "Latitude", "Longitude",
)
MIN_ROWS = 1_000
MIN_VALID_NPI_SHARE = 0.99
MIN_COORDINATE_SHARE = 0.95
DEFAULT_MAX_CHANGE = 0.30   # providers may change by at most 30% between versions


class ValidationFailed(Exception):
    """The file or the load is not safe to publish. Nothing was switched."""


def check_columns(header: list[str] | None) -> None:
    missing = [c for c in REQUIRED_COLUMNS if c not in (header or [])]
    if missing:
        raise ValidationFailed(f"The file is missing columns: {', '.join(missing)}.")


def check_rows(stats: MergeStats) -> None:
    if stats.rows < MIN_ROWS:
        raise ValidationFailed(f"Only {stats.rows} rows; expected at least {MIN_ROWS}.")
    good_npi = 1 - stats.bad_npi / stats.rows
    if good_npi < MIN_VALID_NPI_SHARE:
        raise ValidationFailed(f"Only {good_npi:.1%} of rows have a valid 10-digit NPI.")
    with_coords = 1 - stats.bad_coordinates / max(1, stats.rows - stats.bad_npi)
    if with_coords < MIN_COORDINATE_SHARE:
        raise ValidationFailed(f"Only {with_coords:.1%} of rows have latitude and longitude.")
    if stats.providers == 0:
        raise ValidationFailed("No patient-facing providers found in the file.")


def check_change(new_count: int, previous_count: int | None, max_change: float = DEFAULT_MAX_CHANGE) -> None:
    if not previous_count:
        return
    change = abs(new_count - previous_count) / previous_count
    if change > max_change:
        raise ValidationFailed(
            f"Provider count changed {change:.0%} ({previous_count:,} -> {new_count:,}); the limit is {max_change:.0%}. "
            "If this is expected, raise MAX_CHANGE in the Function settings and upload the file again.")
