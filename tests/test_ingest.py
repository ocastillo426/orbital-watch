"""Unit and offline DQ tests for Bronze->Silver ingestion (src.ingest)."""

from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from src.ingest import (
    fetch_celestrak_gp,
    promote_bronze_to_silver,
    validate_omm_record,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"
VALID_FIXTURE = FIXTURES_DIR / "valid_omm_sample.json"
MALFORMED_FIXTURE = FIXTURES_DIR / "malformed_omm_sample.json"
FIXED_NOW = datetime(2026, 12, 20, 16, 0, 0, tzinfo=timezone.utc)


def _load_fixture(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text

    def raise_for_status(self) -> None:
        return None


def test_validate_omm_record_accepts_valid_fixture() -> None:
    records = _load_fixture(VALID_FIXTURE)
    assert len(records) == 3

    for raw in records:
        normalized, reasons = validate_omm_record(raw, now_utc=FIXED_NOW)
        assert normalized is not None, f"Unexpected rejection for {raw.get('NORAD_CAT_ID')}: {reasons}"
        assert reasons == []
        assert isinstance(normalized["NORAD_CAT_ID"], int)
        assert normalized["NORAD_CAT_ID"] == raw["NORAD_CAT_ID"]
        assert isinstance(normalized["EPOCH"], str)


def test_promote_bronze_to_silver_valid_fixture(tmp_path: Path) -> None:
    records = _load_fixture(VALID_FIXTURE)
    silver_dir = tmp_path / "silver"

    summary = promote_bronze_to_silver(
        records,
        silver_dir=silver_dir,
        run_id="test_valid",
        now_utc=FIXED_NOW,
    )

    assert summary["total_raw"] == 3
    assert summary["valid_count"] == 3
    assert summary["quarantined_count"] == 0
    assert summary["duplicates_removed"] == 0
    assert summary["silver_path"].exists()
    assert summary["quarantine_path"].exists()

    written_silver = json.loads(summary["silver_path"].read_text(encoding="utf-8"))
    written_quarantine = json.loads(summary["quarantine_path"].read_text(encoding="utf-8"))
    assert len(written_silver) == 3
    assert written_quarantine == []


def test_validate_omm_record_quarantine_reasons_malformed_fixture() -> None:
    records = _load_fixture(MALFORMED_FIXTURE)
    by_id: dict[int, list[dict]] = {}
    for rec in records:
        by_id.setdefault(rec["NORAD_CAT_ID"], []).append(rec)

    # (a) Missing required fields: MEAN_MOTION, EPOCH
    norm, reasons = validate_omm_record(by_id[90001][0], now_utc=FIXED_NOW)
    assert norm is None
    joined = " | ".join(reasons)
    assert "MEAN_MOTION" in joined
    assert "EPOCH" in joined

    # (b) OBJECT_ID is null (analyst-object SGP4 TypeError edge case)
    norm, reasons = validate_omm_record(by_id[90002][0], now_utc=FIXED_NOW)
    assert norm is None
    assert any("OBJECT_ID" in r for r in reasons)

    # (c) Invalid orbital physics: ECCENTRICITY=1.25, INCLINATION=210.0
    norm, reasons = validate_omm_record(by_id[90003][0], now_utc=FIXED_NOW)
    assert norm is None
    joined = " | ".join(reasons)
    assert "ECCENTRICITY" in joined
    assert "INCLINATION" in joined

    # (d) Stale epoch: 2020-01-01T00:00:00
    norm, reasons = validate_omm_record(by_id[90004][0], now_utc=FIXED_NOW)
    assert norm is None
    assert any("older than" in r for r in reasons)

    # (e) Both duplicate NORAD_CAT_ID records are individually valid
    assert len(by_id[90005]) == 2
    for dup in by_id[90005]:
        norm, reasons = validate_omm_record(dup, now_utc=FIXED_NOW)
        assert norm is not None
        assert reasons == []


def test_promote_bronze_to_silver_quarantine_and_dedup(tmp_path: Path) -> None:
    records = _load_fixture(MALFORMED_FIXTURE)
    silver_dir = tmp_path / "silver"

    summary = promote_bronze_to_silver(
        records,
        silver_dir=silver_dir,
        run_id="test_malformed",
        now_utc=FIXED_NOW,
    )

    assert summary["total_raw"] == 6
    assert summary["valid_count"] == 1
    assert summary["quarantined_count"] == 4
    assert summary["duplicates_removed"] == 1

    kept = summary["silver_records"][0]
    assert kept["NORAD_CAT_ID"] == 90005
    assert kept["EPOCH"] == "2026-12-20T14:00:00.000000"
    assert kept["ELEMENT_SET_NO"] == 101

    quarantined_ids = {item["record"]["NORAD_CAT_ID"] for item in summary["quarantined_records"]}
    assert quarantined_ids == {90001, 90002, 90003, 90004}


def test_promote_bronze_to_silver_dedup_keeps_latest_regardless_of_order(tmp_path: Path) -> None:
    records = list(reversed(_load_fixture(MALFORMED_FIXTURE)))

    summary = promote_bronze_to_silver(
        records,
        silver_dir=tmp_path / "silver",
        run_id="test_malformed_rev",
        now_utc=FIXED_NOW,
    )

    assert summary["valid_count"] == 1
    assert summary["duplicates_removed"] == 1
    kept = summary["silver_records"][0]
    assert kept["NORAD_CAT_ID"] == 90005
    assert kept["EPOCH"] == "2026-12-20T14:00:00.000000"
    assert kept["ELEMENT_SET_NO"] == 101


def test_fetch_celestrak_gp_cache_hit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bronze_dir = tmp_path / "bronze"
    bronze_dir.mkdir(parents=True)
    cached_payload = _load_fixture(VALID_FIXTURE)
    cached_file = bronze_dir / "stations_20261220T120000Z.json"
    cached_file.write_text(json.dumps(cached_payload), encoding="utf-8")

    def _fail_if_called(*args, **kwargs):
        raise AssertionError("requests.get should not be called on a fresh cache hit")

    monkeypatch.setattr("src.ingest.requests.get", _fail_if_called)

    records, returned_path, from_cache = fetch_celestrak_gp(
        group="stations",
        bronze_dir=bronze_dir,
        cache_ttl_seconds=7200,
    )

    assert from_cache is True
    assert returned_path == cached_file
    assert records == cached_payload


def test_fetch_celestrak_gp_no_gp_data_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bronze_dir = tmp_path / "bronze"

    def _mock_get(*args, **kwargs):
        return _FakeResponse("No GP data found")

    monkeypatch.setattr("src.ingest.requests.get", _mock_get)

    with pytest.raises(ValueError, match="No GP data found"):
        fetch_celestrak_gp(group="nonexistent", bronze_dir=bronze_dir)
