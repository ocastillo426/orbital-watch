"""Offline unit tests for Gold reporting, KPI chart, and MLflow tracking (src.report)."""

import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

import pytest

from src.report import (
    export_gold_artifacts,
    format_alert_summary,
    generate_kpi_chart,
    is_docked_pair,
    log_mlflow_run,
)


def _sample_events() -> list[dict]:
    return [
        {
            "primary_norad_id": 25544,
            "primary_name": "ISS (ZARYA)",
            "secondary_norad_id": 48274,
            "secondary_name": "CSS (TIANHE)",
            "tca_utc": datetime(2026, 12, 22, 18, 30, 0, tzinfo=timezone.utc),
            "miss_distance_km": 4.2,
            "rel_speed_km_s": 7.4,
            "severity": "ALERT",
        },
        {
            "primary_norad_id": 25544,
            "primary_name": "ISS (ZARYA)",
            "secondary_norad_id": 20580,
            "secondary_name": "HUBBLE SPACE TELESCOPE",
            "tca_utc": datetime(2026, 12, 22, 21, 15, 0, tzinfo=timezone.utc),
            "miss_distance_km": 18.5,
            "rel_speed_km_s": 11.2,
            "severity": "WATCH",
        },
    ]


def _sample_ingest_summary(run_id: str, tmp_path: Path) -> dict:
    return {
        "run_id": run_id,
        "total_raw": 10,
        "valid_count": 7,
        "quarantined_count": 2,
        "duplicates_removed": 1,
        "silver_path": tmp_path / "silver" / f"catalog_{run_id}.json",
        "quarantine_path": tmp_path / "silver" / f"quarantine_{run_id}.json",
    }


def test_format_alert_summary_with_events_and_empty() -> None:
    events = _sample_events()
    summary = format_alert_summary(
        events,
        run_id="run-populated-001",
        group="stations",
        horizon_hours=24.0,
        alert_km=5.0,
        watch_km=25.0,
    )

    assert "ALERT" in summary
    assert "WATCH" in summary
    assert "1" in summary
    assert "ISS (ZARYA)" in summary
    assert "CSS (TIANHE)" in summary
    assert "HUBBLE SPACE TELESCOPE" in summary
    assert "4.2" in summary
    assert "18.5" in summary

    empty_summary = format_alert_summary(
        [],
        run_id="run-empty-001",
        group="stations",
        horizon_hours=24.0,
        alert_km=5.0,
        watch_km=25.0,
    )
    assert "No conjunction events within watch threshold." in empty_summary


def test_export_gold_artifacts_writes_json_csv_and_sqlite(tmp_path: Path) -> None:
    run_id = "run-export-001"
    events = _sample_events()
    ingest_summary = _sample_ingest_summary(run_id, tmp_path)
    gold_dir = tmp_path / "gold"

    result = export_gold_artifacts(
        events,
        ingest_summary,
        run_id=run_id,
        group="stations",
        gold_dir=gold_dir,
        horizon_hours=24.0,
        step_minutes=5.0,
        alert_km=5.0,
        watch_km=25.0,
    )

    expected_keys = {
        "run_id",
        "alerts_json_path",
        "alert_text_path",
        "csv_path",
        "sqlite_path",
        "alert_text",
        "alert_count",
        "watch_count",
        "min_miss_distance_km",
    }
    assert expected_keys.issubset(result.keys())
    assert result["run_id"] == run_id
    assert result["alert_count"] == 1
    assert result["watch_count"] == 1
    assert result["min_miss_distance_km"] == pytest.approx(4.2)

    alerts_json_path = Path(result["alerts_json_path"])
    alert_text_path = Path(result["alert_text_path"])
    csv_path = Path(result["csv_path"])
    sqlite_path = Path(result["sqlite_path"])

    assert alerts_json_path.is_file()
    assert alert_text_path.is_file()
    assert csv_path.is_file()
    assert sqlite_path.is_file()
    assert alert_text_path.read_text(encoding="utf-8") == result["alert_text"]

    payload = json.loads(alerts_json_path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    assert payload.get("run_id") == run_id
    assert isinstance(payload.get("events"), list)
    assert len(payload["events"]) == 2

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert len(rows) == 3  # header + 2 data rows
    header = rows[0]
    assert "miss_distance_km" in header
    assert "severity" in header

    with sqlite3.connect(sqlite_path) as conn:
        conn.row_factory = sqlite3.Row
        runs = conn.execute("SELECT * FROM pipeline_runs").fetchall()
        conjunctions = conn.execute("SELECT * FROM conjunctions").fetchall()

    assert len(runs) == 1
    assert runs[0]["min_miss_distance_km"] == pytest.approx(4.2)
    assert len(conjunctions) == 2


def test_export_gold_artifacts_idempotent_on_same_run_id(tmp_path: Path) -> None:
    run_id = "run-idempotent-001"
    events = _sample_events()
    ingest_summary = _sample_ingest_summary(run_id, tmp_path)
    gold_dir = tmp_path / "gold"

    first = export_gold_artifacts(
        events,
        ingest_summary,
        run_id=run_id,
        group="stations",
        gold_dir=gold_dir,
        alert_km=5.0,
        watch_km=25.0,
    )
    second = export_gold_artifacts(
        events,
        ingest_summary,
        run_id=run_id,
        group="stations",
        gold_dir=gold_dir,
        alert_km=5.0,
        watch_km=25.0,
    )

    sqlite_path = Path(second["sqlite_path"])
    assert sqlite_path == Path(first["sqlite_path"])

    with sqlite3.connect(sqlite_path) as conn:
        run_count = conn.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0]
        conjunction_count = conn.execute("SELECT COUNT(*) FROM conjunctions").fetchone()[0]

    assert run_count == 1
    assert conjunction_count == 2


def test_export_gold_artifacts_empty_events(tmp_path: Path) -> None:
    run_id = "run-empty-001"
    ingest_summary = _sample_ingest_summary(run_id, tmp_path)
    gold_dir = tmp_path / "gold"

    result = export_gold_artifacts(
        [],
        ingest_summary,
        run_id=run_id,
        group="stations",
        gold_dir=gold_dir,
        alert_km=5.0,
        watch_km=25.0,
    )

    assert result["alert_count"] == 0
    assert result["watch_count"] == 0
    assert result["min_miss_distance_km"] is None

    with Path(result["csv_path"]).open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert len(rows) == 1  # header only

    with sqlite3.connect(result["sqlite_path"]) as conn:
        conn.row_factory = sqlite3.Row
        runs = conn.execute("SELECT * FROM pipeline_runs").fetchall()
        conjunctions = conn.execute("SELECT * FROM conjunctions").fetchall()

    assert len(runs) == 1
    assert runs[0]["min_miss_distance_km"] is None
    assert len(conjunctions) == 0


def test_generate_kpi_chart_creates_png_for_populated_and_empty(tmp_path: Path) -> None:
    ingest_summary = _sample_ingest_summary("run-chart-001", tmp_path)

    populated_out = tmp_path / "kpi_populated.png"
    populated_path = generate_kpi_chart(
        _sample_events(),
        ingest_summary,
        output_path=populated_out,
        alert_km=5.0,
        watch_km=25.0,
    )
    assert isinstance(populated_path, Path)
    assert populated_path == populated_out
    assert populated_path.is_file()
    assert populated_path.stat().st_size > 1000
    assert populated_path.read_bytes()[:4] == b"\x89PNG"

    empty_out = tmp_path / "kpi_empty.png"
    empty_path = generate_kpi_chart(
        [],
        ingest_summary,
        output_path=empty_out,
        alert_km=5.0,
        watch_km=25.0,
    )
    assert isinstance(empty_path, Path)
    assert empty_path == empty_out
    assert empty_path.is_file()
    assert empty_path.stat().st_size > 1000
    assert empty_path.read_bytes()[:4] == b"\x89PNG"


def test_log_mlflow_run_persists_local_tracking(tmp_path: Path) -> None:
    tracking_dir = tmp_path / "mlruns"
    artifact_file = tmp_path / "summary.txt"
    artifact_file.write_text("orbital-watch test artifact\n", encoding="utf-8")

    mlflow_run_id = log_mlflow_run(
        run_id="run-mlflow-001",
        params={"group": "stations", "horizon_hours": 24.0, "alert_km": 5.0},
        metrics={
            "alert_count": 1.0,
            "watch_count": 1.0,
            "min_miss_distance_km": None,
        },
        artifact_paths=[artifact_file],
        tracking_dir=tracking_dir,
        experiment_name="orbital-watch",
    )

    assert isinstance(mlflow_run_id, str)
    assert mlflow_run_id.strip() != ""
    assert tracking_dir.exists()
    assert any(tracking_dir.rglob("*"))


def _docked_event() -> dict:
    return {
        "primary_norad_id": 25544,
        "primary_name": "ISS (ZARYA)",
        "secondary_norad_id": 99001,
        "secondary_name": "CREW DRAGON DOCKED",
        "tca_utc": datetime(2026, 12, 22, 18, 0, 0, tzinfo=timezone.utc),
        "miss_distance_km": 0.0,
        "rel_speed_km_s": 0.0,
        "severity": "ALERT",
    }


def test_is_docked_pair_classification() -> None:
    assert is_docked_pair({"miss_distance_km": 0.0, "rel_speed_km_s": 0.0}) is True
    assert is_docked_pair({"miss_distance_km": 0.05, "rel_speed_km_s": 0.0005}) is True
    assert is_docked_pair({"miss_distance_km": 0.532, "rel_speed_km_s": 0.001}) is True
    assert is_docked_pair({"miss_distance_km": 2.121, "rel_speed_km_s": 0.002}) is True
    # High-speed flyby at close range must NOT be filtered as docked
    assert is_docked_pair({"miss_distance_km": 0.05, "rel_speed_km_s": 7.5}) is False
    assert is_docked_pair({"miss_distance_km": 0.532, "rel_speed_km_s": 0.02}) is False
    # Separation at or above 5.0 km must remain dynamic even at low relative speed
    assert is_docked_pair({"miss_distance_km": 5.5, "rel_speed_km_s": 0.0}) is False
    assert is_docked_pair({"miss_distance_km": 5.5, "rel_speed_km_s": 0.001}) is False


def test_format_alert_summary_separates_docked_and_dynamic_events() -> None:
    mixed_events = [*_sample_events(), _docked_event()]
    mixed_summary = format_alert_summary(
        mixed_events,
        run_id="run-mixed-001",
        group="stations",
        horizon_hours=24.0,
        alert_km=5.0,
        watch_km=25.0,
    )

    assert "ISS (ZARYA)" in mixed_summary
    assert "CSS (TIANHE)" in mixed_summary
    assert "HUBBLE SPACE TELESCOPE" in mixed_summary
    assert "Docked / co-moving pairs filtered:" in mixed_summary
    assert "No dynamic (non-docked) conjunction events within watch threshold." not in mixed_summary

    docked_only_summary = format_alert_summary(
        [_docked_event()],
        run_id="run-docked-only-001",
        group="stations",
        horizon_hours=24.0,
        alert_km=5.0,
        watch_km=25.0,
    )
    assert (
        "No dynamic (non-docked) conjunction events within watch threshold."
        in docked_only_summary
    )
    assert "Docked / co-moving pairs filtered:" in docked_only_summary


def test_export_gold_artifacts_tracks_dynamic_and_docked_counts(tmp_path: Path) -> None:
    run_id = "run-docked-counts-001"
    events = [*_sample_events(), _docked_event()]
    ingest_summary = _sample_ingest_summary(run_id, tmp_path)
    gold_dir = tmp_path / "gold"

    result = export_gold_artifacts(
        events,
        ingest_summary,
        run_id=run_id,
        group="stations",
        gold_dir=gold_dir,
        horizon_hours=24.0,
        step_minutes=5.0,
        alert_km=5.0,
        watch_km=25.0,
    )

    assert result["dynamic_alert_count"] == 1
    assert result["docked_pair_count"] == 1
    assert result["alert_count"] == 2
    assert result["watch_count"] == 1

    alerts_json_path = Path(result["alerts_json_path"])
    payload = json.loads(alerts_json_path.read_text(encoding="utf-8"))
    assert payload["counts"]["dynamic_alert_count"] == 1
    assert payload["counts"]["docked_pair_count"] == 1
