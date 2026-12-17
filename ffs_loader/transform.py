"""Turns DHCS CSV rows into the documents the app reads from Cosmos DB.

- Every value is read as text, so ZIP codes and NPIs keep their leading zeros.
- Only patient-facing clinical provider types are kept (brief section 3).
- Rows are merged by NPI + address; specialties are combined.
- ZIP / city / county centre points ("places") are built from the provider coordinates.

The field names match the .NET app's Provider and Place classes (camelCase in Cosmos DB).
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median
from typing import Iterable, Mapping

PRIMARY_CARE = "primary_care"
SPECIALIST = "specialist"
MENTAL_HEALTH = "mental_health"
COMMUNITY_CLINIC = "community_clinic"
OPTOMETRY = "optometry"
PODIATRY = "podiatry"
PHARMACY = "pharmacy"
MIDWIFE = "midwife"
PHYSICAL_THERAPY = "physical_therapy"

PRIMARY_CARE_SPECIALTIES = {"01", "08", "38", "40", "41"}
PSYCHIATRY_SPECIALTIES = {"26", "27", "36"}
# NUCC taxonomy prefixes used when FI_Provider_Specialty is blank
PRIMARY_CARE_TAXONOMIES = ("207Q", "207R", "208000000X", "208D", "207QG")
PSYCHIATRY_TAXONOMIES = ("2084P0800X", "2084P0804X")
CLINIC_TYPES = (
    "RURAL HEALTH CLINICS/FEDERALLY QUALIFIED HEALTH CENTER", "COMMUNITY CLINIC", "TRIBAL FQHC",
    "COUNTY CLINICS NOT ASSOCIATED WITH HOSPITAL", "INDIAN HEALTH SERVICES",
)
MENTAL_HEALTH_TYPES = (
    "MARRIAGE AND FAMILY THERAPIST", "LICENSED CLINICAL SOCIAL WORKER", "LICENSED PROFESSIONAL CLINICAL COUNSELOR",
    "PSYCHOLOGIST",
)
DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%Y%m%d", "%m/%d/%Y %I:%M:%S %p")

_SPACES = re.compile(r"\s+")
_NON_DIGITS = re.compile(r"\D")
# A website the app may show as a link: http(s) or a bare host name, no spaces, quotes or angle brackets.
_WEBSITE = re.compile(r"^(?:https?://)?[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9-]+)+(?::\d{1,5})?"
                      r"(?:[/?#][^\s\"'<>\\`]*)?$", re.IGNORECASE)
MAX_WEBSITE_CHARS = 500


def categorize(provider_type: str, specialty_codes: Iterable[str], taxonomy: str | None) -> list[str]:
    """DHCS provider type + specialty codes -> app categories. Empty list = not a patient-facing type."""
    ptype = provider_type.strip().upper()
    codes = {c.strip().zfill(2) for c in specialty_codes if c.strip()} - {"00"}
    tax = (taxonomy or "").strip().upper()
    cats: set[str] = set()

    if ptype == "PHYSICIANS" or ptype.startswith("PHYSICIAN GROUP"):
        if codes & PRIMARY_CARE_SPECIALTIES or (not codes and tax.startswith(PRIMARY_CARE_TAXONOMIES)):
            cats.add(PRIMARY_CARE)
        if codes & PSYCHIATRY_SPECIALTIES or (not codes and tax.startswith(PSYCHIATRY_TAXONOMIES)):
            cats.add(MENTAL_HEALTH)
        if codes - PRIMARY_CARE_SPECIALTIES - PSYCHIATRY_SPECIALTIES or not cats:
            cats.add(SPECIALIST)
    elif "NURSE PRACTI" in ptype:          # the source spells it PRACTIONER
        cats.add(PRIMARY_CARE)
    elif "NURSE MIDWIFE" in ptype:
        cats.add(MIDWIFE)
    elif any(t in ptype for t in CLINIC_TYPES):
        cats.update((COMMUNITY_CLINIC, PRIMARY_CARE))
    elif any(t in ptype for t in MENTAL_HEALTH_TYPES):
        cats.add(MENTAL_HEALTH)
    elif "OPTOMETR" in ptype:
        cats.add(OPTOMETRY)
    elif "PODIATR" in ptype:
        cats.add(PODIATRY)
    elif "PHARMAC" in ptype:
        cats.add(PHARMACY)
    elif "PHYSICAL THERAPIST" in ptype:
        cats.add(PHYSICAL_THERAPY)
    return sorted(cats)


@dataclass
class MergeStats:
    rows: int = 0
    bad_npi: int = 0
    bad_coordinates: int = 0
    not_patient_facing: int = 0
    providers: int = 0
    places: int = 0

    @property
    def skipped(self) -> int:
        return self.bad_npi + self.bad_coordinates + self.not_patient_facing


@dataclass
class MergeResult:
    providers: list[dict] = field(default_factory=list)
    places: list[dict] = field(default_factory=list)
    stats: MergeStats = field(default_factory=MergeStats)


def merge(rows: Iterable[Mapping[str, str | None]]) -> MergeResult:
    stats = MergeStats()
    groups: dict[str, list[Mapping[str, str | None]]] = defaultdict(list)
    for r in rows:
        stats.rows += 1
        npi = _v(r, "NPI").strip()
        if len(npi) != 10 or not npi.isdigit():
            stats.bad_npi += 1
            continue
        if _coord(_v(r, "Latitude")) is None or _coord(_v(r, "Longitude")) is None:
            stats.bad_coordinates += 1
            continue
        key = f"{npi}|{_norm(_v(r, 'Address'))}|{_norm(_v(r, 'Address2'))}|{_zip5(_v(r, 'ZIP'))}"
        groups[key].append(r)

    providers: list[dict] = []
    for key, g in groups.items():
        first = g[0]
        codes = list(dict.fromkeys(c.strip().zfill(2) for r in g if (c := _v(r, "FI_Provider_Specialty_CD")).strip()))
        cats = sorted({c for r in g for c in categorize(_v(r, "FI_Provider_Type"), codes, _v(r, "Provider_Taxonomy"))})
        if not cats:
            stats.not_patient_facing += len(g)
            continue

        lat = round(_coord(_v(first, "Latitude")) or 0, 5)
        lon = round(_coord(_v(first, "Longitude")) or 0, 5)
        phones = [_NON_DIGITS.sub("", _v(r, "Phone_Number")) for r in g]
        taxonomy = _blank(_v(first, "Provider_Taxonomy"))
        dates = [d for r in g if (d := _date(_v(r, "Enroll_Status_Eff_DT")))]
        doc = {
            "id": f"{_v(first, 'NPI').strip()}-{hashlib.sha256(key.encode()).hexdigest()[:12]}",
            "county": _title(_v(first, "County")),
            "npi": _v(first, "NPI").strip(),
            "isOrganization": "2" in _v(first, "NPI_Type"),
            "name": _v(first, "Legal_Name").strip(),
            "providerType": _v(first, "FI_Provider_Type").strip(),
            "categories": cats,
            "specialtyCodes": codes,
            "specialties": list(dict.fromkeys(s for r in g if (s := _v(r, "FI_Provider_Specialty").strip()))),
            "taxonomy": taxonomy if taxonomy != "No Taxonomy Provided" else None,
            "address": _v(first, "Address").strip(),
            "address2": _blank(_v(first, "Address2")),
            "city": _v(first, "City").strip().upper(),
            "zip": _zip5(_v(first, "ZIP")),
            "latitude": lat,
            "longitude": lon,
            "location": {"type": "Point", "coordinates": [lon, lat]},   # GeoJSON: [longitude, latitude]
            "phone": next((p for p in phones if len(p) == 10), None),
            "languages": sorted({lang for r in g for lang in _languages(r)}, key=str.lower),
            "telehealth": _yes_no(_v(r, "Telehealth_Services") for r in g),
            "accepting": next((v for r in g if (v := _v(r, "Medicaid_Patients").strip().upper()) in ("B", "F", "M", "N")), "unknown"),
            "chip": _yes_no(_v(r, "CHIP_Patients") for r in g),
            "accessibleFeatures": sorted({k[4:].lower() for r in g for k, v in r.items()
                                          if k and k.lower().startswith("acc_") and (v or "").strip().upper() == "Y"}),
            "website": next((w for r in g if (w := _website(_v(r, "Provider_Website")))), None),
            "billingProvider": any("non-billing" not in _v(r, "Billing_Provider").lower() for r in g),
            "enrolledSince": min(dates).isoformat() if dates else None,
        }
        providers.append({k: v for k, v in doc.items() if v is not None})

    places = build_places(providers)
    stats.providers, stats.places = len(providers), len(places)
    return MergeResult(providers, places, stats)


def build_places(providers: list[dict]) -> list[dict]:
    """Centre point per ZIP, city and county. Median resists the few rows whose ZIP doesn't match the county."""
    places: list[dict] = []
    for prefix, field_name in (("zip", "zip"), ("city", "city"), ("county", "county")):
        groups: dict[str, list[dict]] = defaultdict(list)
        for p in providers:
            if value := p.get(field_name):
                groups[value.upper()].append(p)
        for name, g in groups.items():
            places.append({
                "id": f"{prefix}:{name}",
                "name": name,
                "county": Counter(p["county"] for p in g).most_common(1)[0][0],
                "latitude": round(median(p["latitude"] for p in g), 5),
                "longitude": round(median(p["longitude"] for p in g), 5),
            })
    return places


# ---------------------------------------------------------------- helpers

def _v(row: Mapping[str, str | None], name: str) -> str:
    return row.get(name) or ""


def _coord(s: str) -> float | None:
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    return v if v != 0 else None


def _zip5(z: str) -> str:
    d = _NON_DIGITS.sub("", z)
    return d[:5]


def _norm(s: str) -> str:
    return _SPACES.sub(" ", s.strip().upper())


def _blank(s: str) -> str | None:
    s = s.strip()
    return s or None


def _website(s: str) -> str | None:
    """The provider website, or None if it isn't a plain http(s) address.

    The value comes straight from the uploaded file and the app shows it as a link, so anything like
    javascript:, data: or text with markup is dropped instead of being stored.
    """
    s = s.strip()
    if not s or len(s) > MAX_WEBSITE_CHARS or not _WEBSITE.match(s):
        return None
    return s


def _title(s: str) -> str:
    return s.strip().lower().title()


def _yes_no(values: Iterable[str]) -> str:
    v = {x.strip().upper() for x in values}
    return "Y" if "Y" in v else "N" if "N" in v else "unknown"


def _languages(r: Mapping[str, str | None]) -> list[str]:
    out = []
    for col in ("Threshold_Languages", "Other_Languages"):
        for part in re.split(r"[,;/]", _v(r, col)):
            part = part.strip()
            if len(part) > 1:
                out.append(_title(part))
    return out


def _date(s: str):
    s = s.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None
