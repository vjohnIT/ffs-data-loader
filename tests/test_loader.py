"""Offline tests: an in-memory target stands in for Cosmos DB. Run: cd loader && python -m pytest -q"""
import asyncio
import csv
import os

import pytest

from ffs_loader.pipeline import load_file
from ffs_loader.transform import categorize, merge
from ffs_loader.validate import ValidationFailed, check_change
from ffs_loader.versioning import BadFileName, blob_name_from_subject, version_from_name

HEADER = ["NPI", "NPI_Type", "Legal_Name", "FI_Provider_Type", "FI_Provider_Specialty", "FI_Provider_Specialty_CD",
          "Provider_Taxonomy", "Address", "Address2", "City", "State", "ZIP", "County", "Latitude", "Longitude",
          "Phone_Number", "Threshold_Languages", "Other_Languages", "Telehealth_Services", "Medicaid_Patients",
          "CHIP_Patients", "Acc_Parking", "Acc_Restroom", "Provider_Website", "Billing_Provider", "Enroll_Status_Eff_DT"]


def row(npi="1234567890", ptype="PHYSICIANS", spec="Family Practice", code="08", addr="1 Main St", zip_="92570-1234",
        county="RIVERSIDE", lat="33.78", lon="-117.23", phone="951-555-1234", langs="English,Spanish", tele=""):
    return {"NPI": npi, "NPI_Type": "Type 1", "Legal_Name": "DOE, JANE MD", "FI_Provider_Type": ptype,
            "FI_Provider_Specialty": spec, "FI_Provider_Specialty_CD": code, "Provider_Taxonomy": "No Taxonomy Provided",
            "Address": addr, "Address2": "", "City": "PERRIS", "State": "CA", "ZIP": zip_, "County": county,
            "Latitude": lat, "Longitude": lon, "Phone_Number": phone, "Threshold_Languages": langs,
            "Other_Languages": "", "Telehealth_Services": tele, "Medicaid_Patients": "", "CHIP_Patients": "",
            "Acc_Parking": "Y", "Acc_Restroom": "", "Provider_Website": "", "Billing_Provider": "FFS Billing Provider",
            "Enroll_Status_Eff_DT": "01/15/2020"}


class FakeTarget:
    """In-memory Cosmos stand-in."""

    def __init__(self, env, fail_on_write=False):
        self.env = env
        self.containers: dict[str, list[dict]] = {}
        self.meta: dict[str, dict] = {}
        self.fail_on_write = fail_on_write

    async def get_active(self):
        return self.meta.get("active")

    async def create_containers(self, version):
        for name in (f"providers_{version}", f"places_{version}"):
            self.containers.setdefault(name, [])
        return f"providers_{version}", f"places_{version}"

    async def write(self, container, docs):
        if self.fail_on_write:
            raise ConnectionError("network blip")
        self.containers[container] = list(docs)

    async def count(self, container):
        return len(self.containers[container])

    async def sample_search(self, providers_container, places):
        return len(self.containers[providers_container])

    async def switch(self, active):
        self.meta["active"] = {**active, "id": "active"}

    async def record(self, doc):
        self.meta[doc["id"]] = doc

    async def cleanup(self, keep):
        removed = [n for n in self.containers if n.split("_")[1] not in keep]
        for n in removed:
            del self.containers[n]
        return removed

    async def close(self):
        pass


def write_csv(tmp_path, name, rows):
    path = os.path.join(tmp_path, name)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:   # with a BOM, like the DHCS file
        w = csv.DictWriter(f, fieldnames=HEADER)
        w.writeheader()
        w.writerows(rows)
    return path


def many_rows(n, county="RIVERSIDE"):
    return [row(npi=f"{1000000000 + i}", addr=f"{i} Main St", county=county) for i in range(n)]


# ---------------------------------------------------------------- transform

def test_categorize():
    assert "primary_care" in categorize("PHYSICIANS", ["08"], None)
    assert "mental_health" in categorize("PHYSICIANS", ["36"], None)
    assert categorize("PHYSICIANS", ["06"], None) == ["specialist"]
    assert categorize("CERTIFIED NURSE PRACTIONER", [], None) == ["primary_care"]
    assert "community_clinic" in categorize("RURAL HEALTH CLINICS/FEDERALLY QUALIFIED HEALTH CENTER", [], None)
    assert categorize("HOSPICE", [], None) == []


def test_merge_combines_rows_by_npi_and_address():
    r = merge([row(code="08", spec="Family Practice"), row(code="40", spec="Pediatrics", tele="Y"),
               row(npi="1111111111", ptype="HOSPICE", addr="9 Elm")])
    assert r.stats.not_patient_facing == 1
    [p] = r.providers
    assert p["specialtyCodes"] == ["08", "40"]
    assert p["specialties"] == ["Family Practice", "Pediatrics"]
    assert p["telehealth"] == "Y"
    assert p["phone"] == "9515551234"
    assert p["zip"] == "92570"
    assert p["county"] == "Riverside"
    assert p["languages"] == ["English", "Spanish"]
    assert p["accessibleFeatures"] == ["parking"]
    assert p["location"] == {"type": "Point", "coordinates": [-117.23, 33.78]}
    assert p["enrolledSince"] == "2020-01-15"
    assert "taxonomy" not in p and "address2" not in p          # empty values are left out
    assert p["id"].startswith("1234567890-") and len(p["id"]) == 23
    assert {x["id"] for x in r.places} == {"zip:92570", "city:PERRIS", "county:RIVERSIDE"}


def test_merge_keeps_leading_zeros_and_skips_bad_rows():
    r = merge([row(npi="0123456789", zip_="01234"), row(npi="12345", addr="2 A"), row(lat="", addr="3 B")])
    assert [p["npi"] for p in r.providers] == ["0123456789"]
    assert r.providers[0]["zip"] == "01234"
    assert (r.stats.bad_npi, r.stats.bad_coordinates) == (1, 1)


def test_ids_are_stable_between_runs():
    assert merge([row()]).providers[0]["id"] == merge([row()]).providers[0]["id"]


# ---------------------------------------------------------------- versioning and validation

def test_version_from_file_name():
    assert version_from_name("medi-cal-ffs-provider-listing_11_02_26.csv") == "20261102"
    assert version_from_name("incoming/x_1_5_2027.CSV") == "20270105"
    with pytest.raises(BadFileName):
        version_from_name("providers.csv")
    with pytest.raises(BadFileName):
        version_from_name("x_13_40_26.csv")


def test_blob_subject():
    assert blob_name_from_subject("/blobServices/default/containers/incoming/blobs/a_11_02_26.csv") == \
        ("incoming", "a_11_02_26.csv")


def test_change_limit():
    check_change(110, 100)
    check_change(5000, None)
    with pytest.raises(ValidationFailed):
        check_change(50, 100)


# ---------------------------------------------------------------- pipeline

def test_loads_staging_then_prod_and_switches(tmp_path):
    path = write_csv(tmp_path, "medi-cal-ffs-provider-listing_11_02_26.csv", many_rows(1200))
    stg, prd = FakeTarget("staging"), FakeTarget("prod")
    result = asyncio.run(load_file(path, os.path.basename(path), [stg, prd]))

    assert result.ok and [r.status for r in result.results] == ["loaded", "loaded"]
    for t in (stg, prd):
        active = t.meta["active"]
        assert active["version"] == "20261102" and active["providers"] == 1200
        assert active["providersContainer"] == "providers_20261102"
        assert t.meta["load-20261102"]["status"] == "loaded"


def test_same_version_again_is_skipped_and_new_version_keeps_previous_for_rollback(tmp_path):
    stg = FakeTarget("staging")
    first = write_csv(tmp_path, "f_11_02_26.csv", many_rows(1200))
    asyncio.run(load_file(first, "f_11_02_26.csv", [stg]))

    again = asyncio.run(load_file(first, "f_11_02_26.csv", [stg]))
    assert again.results[0].status == "skipped"

    second = write_csv(tmp_path, "f_12_01_26.csv", many_rows(1250))
    asyncio.run(load_file(second, "f_12_01_26.csv", [stg]))
    third = write_csv(tmp_path, "f_01_05_27.csv", many_rows(1260))
    asyncio.run(load_file(third, "f_01_05_27.csv", [stg]))
    assert stg.meta["active"]["version"] == "20270105"
    assert stg.meta["active"]["previousVersion"] == "20261201"
    assert sorted(stg.containers) == ["places_20261201", "places_20270105", "providers_20261201", "providers_20270105"]


def test_staging_failure_leaves_prod_untouched(tmp_path):
    path = write_csv(tmp_path, "f_11_02_26.csv", many_rows(1200))
    stg, prd = FakeTarget("staging", fail_on_write=True), FakeTarget("prod")
    result = asyncio.run(load_file(path, "f_11_02_26.csv", [stg, prd]))

    assert not result.ok and result.retryable
    assert [r.status for r in result.results] == ["failed", "skipped"]
    assert "active" not in stg.meta and "active" not in prd.meta


def test_big_drop_in_providers_is_refused(tmp_path):
    stg = FakeTarget("staging")
    asyncio.run(load_file(write_csv(tmp_path, "f_11_02_26.csv", many_rows(2000)), "f_11_02_26.csv", [stg]))
    result = asyncio.run(load_file(write_csv(tmp_path, "f_12_01_26.csv", many_rows(1200)), "f_12_01_26.csv", [stg]))

    assert result.results[0].status == "failed" and not result.retryable
    assert stg.meta["active"]["version"] == "20261102"     # still the old data


def test_file_with_missing_columns_is_refused(tmp_path):
    path = os.path.join(tmp_path, "f_11_02_26.csv")
    with open(path, "w", encoding="utf-8") as f:
        f.write("NPI,Name\n1234567890,X\n")
    with pytest.raises(ValidationFailed):
        asyncio.run(load_file(path, "f_11_02_26.csv", [FakeTarget("staging")]))


def test_older_load_finishing_late_does_not_switch_back(tmp_path):
    class RaceTarget(FakeTarget):
        """A newer version goes live while this load is writing."""
        async def write(self, container, docs):
            await super().write(container, docs)
            if container.startswith("providers_"):
                self.meta["active"] = {"id": "active", "version": "20270105", "providers": 1200}

    t = RaceTarget("staging")
    result = asyncio.run(load_file(write_csv(tmp_path, "f_12_01_26.csv", many_rows(1200)), "f_12_01_26.csv", [t]))
    assert result.results[0].status == "skipped"
    assert t.meta["active"]["version"] == "20270105"
    assert t.meta["load-20261201"]["status"] == "superseded"


def test_job_settings_from_environment(monkeypatch):
    from ffs_loader.job import envs, target_settings
    monkeypatch.setenv("TARGET_ENVS", "staging, prod")
    monkeypatch.setenv("STAGING_COSMOS_ENDPOINT", "https://s.documents.azure.com:443/")
    monkeypatch.setenv("STAGING_COSMOS_ACCOUNT", "s")
    monkeypatch.setenv("STAGING_RESOURCE_GROUP", "rg-s")
    monkeypatch.setenv("AZURE_SUBSCRIPTION_ID", "sub")
    assert envs() == ["staging", "prod"]
    s = target_settings("staging")
    assert (s.account_name, s.resource_group, s.subscription_id) == ("s", "rg-s", "sub")


ACCOUNT = "/subscriptions/s/resourceGroups/rg-ffs-loader/providers/Microsoft.Storage/storageAccounts/stffsdataabcde"


def test_trigger_function_filters_events_and_keeps_job_settings():
    import sys, types
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "function"))
    from function_app import blob_from_event, execution_template

    ok = {"eventType": "Microsoft.Storage.BlobCreated", "topic": ACCOUNT,
          "subject": "/blobServices/default/containers/incoming/blobs/f_12_01_26.csv"}
    assert blob_from_event(ok, ACCOUNT) == "f_12_01_26.csv"
    assert blob_from_event({**ok, "subject": ok["subject"].replace("incoming", "processed")}, ACCOUNT) is None
    assert blob_from_event({**ok, "subject": ok["subject"].replace(".csv", ".json")}, ACCOUNT) is None
    assert blob_from_event({**ok, "eventType": "Microsoft.Storage.BlobDeleted"}, ACCOUNT) is None

    E = lambda name, value=None, secret_ref=None: types.SimpleNamespace(name=name, value=value, secret_ref=secret_ref)
    c = types.SimpleNamespace(name="loader", image="acr.azurecr.io/ffs-loader:abc",
                              env=[E("TARGET_ENVS", "staging,prod"), E("BLOB_NAME", "old.csv"), E("K", secret_ref="k")],
                              resources=types.SimpleNamespace(cpu=1.0, memory="2Gi"))
    t = execution_template(types.SimpleNamespace(template=types.SimpleNamespace(containers=[c])), "f_12_01_26.csv")
    [ct] = t["containers"]
    assert ct["image"] == "acr.azurecr.io/ffs-loader:abc"
    assert {"name": "TARGET_ENVS", "value": "staging,prod"} in ct["env"]
    assert {"name": "K", "secretRef": "k"} in ct["env"]
    assert [e for e in ct["env"] if e["name"] == "BLOB_NAME"] == [{"name": "BLOB_NAME", "value": "f_12_01_26.csv"}]


# ---------------------------------------------------------------- input safety


@pytest.mark.parametrize("name", [
    "medi-cal-ffs-provider-listing_11_02_26.csv", "F_1_2_2026.CSV", "provider listing (2)_11_02_26.csv",
])
def test_safe_blob_names_are_accepted(name):
    from ffs_loader.versioning import check_blob_name
    assert check_blob_name(name) == name


@pytest.mark.parametrize("name", [
    "", "../f_11_02_26.csv", "a/f_11_02_26.csv", "..\\f_11_02_26.csv", "f..x_11_02_26.csv", ".hidden_11_02_26.csv",
    "f_11_02_26.csv\nINFO forged log line", "f_11_02_26.csv.exe", "f_11_02_26.json", "x" * 300 + "_11_02_26.csv",
    "f\x00_11_02_26.csv", "f;rm -rf_11_02_26.csv",
])
def test_unsafe_blob_names_are_refused(name):
    from ffs_loader.versioning import check_blob_name
    with pytest.raises(BadFileName):
        check_blob_name(name)


def test_load_file_refuses_unsafe_name(tmp_path):
    path = write_csv(tmp_path, "f_11_02_26.csv", many_rows(1200))
    with pytest.raises(BadFileName):
        asyncio.run(load_file(path, "../f_11_02_26.csv", [FakeTarget("staging")]))


def test_job_refuses_unsafe_blob_name(monkeypatch):
    from ffs_loader import job
    monkeypatch.setenv("BLOB_NAME", "../../etc/f_11_02_26.csv")
    monkeypatch.setattr(job, "run", lambda name: pytest.fail("must not start a load"))
    with pytest.raises(SystemExit) as e:
        job.main()
    assert e.value.code == 2


def test_websites_that_are_not_plain_links_are_dropped():
    from ffs_loader.transform import _website
    assert _website(" www.example.org ") == "www.example.org"
    assert _website("https://example.org/find?x=1") == "https://example.org/find?x=1"
    for bad in ("javascript:alert(1)", "data:text/html,<b>x</b>", 'http://a.org/"><script>x</script>',
                "vbscript:msgbox", "//evil.example", "ftp://a.org", "see office", "https://a.org/" + "x" * 600):
        assert _website(bad) is None, bad

    [doc] = merge([{**row(), "Provider_Website": "javascript:alert(document.cookie)"}]).providers
    assert "website" not in doc


def test_too_many_rows_is_refused(tmp_path, monkeypatch):
    from ffs_loader import pipeline
    monkeypatch.setattr(pipeline, "MAX_ROWS", 1500)
    path = write_csv(tmp_path, "f_11_02_26.csv", many_rows(1600))
    with pytest.raises(ValidationFailed, match="more than 1,500 rows"):
        asyncio.run(load_file(path, "f_11_02_26.csv", [FakeTarget("staging")]))


def test_huge_field_and_bad_encoding_are_rejected_not_crashed(tmp_path):
    path = write_csv(tmp_path, "f_11_02_26.csv", many_rows(1200))
    with open(path, "a", encoding="utf-8", newline="") as f:
        f.write('1234567890,"' + "A" * 200_000 + '"\r\n')
    with pytest.raises(ValidationFailed, match="not a readable UTF-8 CSV"):
        asyncio.run(load_file(path, "f_11_02_26.csv", [FakeTarget("staging")]))

    bad = os.path.join(tmp_path, "g_11_02_26.csv")
    with open(bad, "wb") as f:
        f.write(",".join(HEADER).encode() + b"\r\n\xff\xfe\xfa not utf-8\r\n")
    with pytest.raises(ValidationFailed, match="not a readable UTF-8 CSV"):
        asyncio.run(load_file(bad, "g_11_02_26.csv", [FakeTarget("staging")]))


def test_failure_message_in_report_is_bounded(tmp_path):
    class Noisy(FakeTarget):
        async def write(self, container, docs):
            raise RuntimeError("x" * 5000)

    path = write_csv(tmp_path, "f_11_02_26.csv", many_rows(1200))
    result = asyncio.run(load_file(path, "f_11_02_26.csv", [Noisy("staging")]))
    msg = result.results[0].message
    assert msg.startswith("RuntimeError: ") and len(msg) <= 510


def test_cli_emulator_mode_only_for_localhost(monkeypatch):
    from ffs_loader import cli
    monkeypatch.setattr("sys.argv", ["cli", "f_11_02_26.csv", "--endpoint", "https://acct.documents.azure.com:443/",
                                     "--key", "k", "--emulator"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2


def _trigger():
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "function"))
    import function_app
    return function_app


def test_trigger_only_trusts_events_from_our_storage_account():
    f = _trigger()
    ok = {"eventType": "Microsoft.Storage.BlobCreated", "topic": ACCOUNT,
          "subject": "/blobServices/default/containers/incoming/blobs/f_12_01_26.csv"}
    assert f.blob_from_event({**ok, "topic": ACCOUNT.upper()}, ACCOUNT) == "f_12_01_26.csv"
    assert f.blob_from_event({**ok, "topic": ACCOUNT.replace("abcde", "evil1")}, ACCOUNT) is None
    assert f.blob_from_event({k: v for k, v in ok.items() if k != "topic"}, ACCOUNT) is None
    assert f.blob_from_event(ok, None) is None   # not configured: fail closed


@pytest.mark.parametrize("blob", [
    "../f_12_01_26.csv", "a/f_12_01_26.csv", "a/../../f_12_01_26.csv", "f_12_01_26.csv\nforged", "x" * 300 + ".csv",
    "-f_12_01_26.csv",
])
def test_trigger_refuses_unsafe_blob_names(blob):
    f = _trigger()
    ev = {"eventType": "Microsoft.Storage.BlobCreated", "topic": ACCOUNT,
          "subject": f"/blobServices/default/containers/incoming/blobs/{blob}"}
    assert f.blob_from_event(ev, ACCOUNT) is None


def test_trigger_parses_only_single_event_messages():
    import json
    f = _trigger()
    ev = {"eventType": "Microsoft.Storage.BlobCreated"}
    assert f.parse_message(json.dumps(ev).encode()) == ev
    assert f.parse_message(json.dumps([ev]).encode()) == ev
    assert f.parse_message(json.dumps([ev, ev]).encode()) is None
    assert f.parse_message(b"not json") is None
    assert f.parse_message(b"\xff\xfe") is None
    assert f.parse_message(b'"a string"') is None
    assert f.parse_message(b" " * (f.MAX_MESSAGE_BYTES + 1)) is None
