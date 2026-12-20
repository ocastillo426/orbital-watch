"""Unit and synthetic known-answer tests for SGP4 propagation and screening (src.propagate)."""

from datetime import datetime, timezone
import json
from pathlib import Path

import numpy as np
import pytest

from src.propagate import (
    build_satellites,
    propagate_ephemeris,
    screen_conjunctions,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"
VALID_FIXTURE = FIXTURES_DIR / "valid_omm_sample.json"
FIXED_START = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)


def _load_valid_fixture() -> list[dict]:
    return json.loads(VALID_FIXTURE.read_text(encoding="utf-8"))


def _make_synthetic_omm(norad_id: int, name: str, mean_anomaly: float = 120.0) -> dict:
    return {
        "OBJECT_NAME": name,
        "OBJECT_ID": f"2026-{norad_id % 1000:03d}A",
        "EPOCH": "2026-12-20T12:00:00.000000",
        "MEAN_MOTION": 15.20,
        "ECCENTRICITY": 0.0005,
        "INCLINATION": 51.64,
        "RA_OF_ASC_NODE": 180.0,
        "ARG_OF_PERICENTER": 90.0,
        "MEAN_ANOMALY": mean_anomaly,
        "EPHEMERIS_TYPE": 0,
        "CLASSIFICATION_TYPE": "U",
        "NORAD_CAT_ID": norad_id,
        "ELEMENT_SET_NO": 1,
        "REV_AT_EPOCH": 100,
        "BSTAR": 0.0001,
        "MEAN_MOTION_DOT": 0.0,
        "MEAN_MOTION_DDOT": 0.0,
    }


def test_build_satellites_and_propagate_ephemeris_valid_fixture() -> None:
    records = _load_valid_fixture()
    sats = build_satellites(records)
    assert len(sats) == 3

    eph = propagate_ephemeris(
        sats,
        start_utc=FIXED_START,
        horizon_minutes=30,
        step_seconds=60,
    )

    n_sats = len(sats)
    n_steps = len(eph["timestamps"])
    assert n_steps == 31
    assert eph["positions"].shape == (n_sats, n_steps, 3)
    assert eph["velocities"].shape == (n_sats, n_steps, 3)
    assert eph["errors"].shape == (n_sats, n_steps)

    assert np.all(np.isfinite(eph["positions"]))
    assert np.all(np.isfinite(eph["velocities"]))
    assert np.all(eph["errors"] == 0)

    radii_km = np.linalg.norm(eph["positions"], axis=-1)
    assert np.all(radii_km >= 6500.0)
    assert np.all(radii_km <= 7500.0)


def test_screen_conjunctions_colocated_synthetic_known_answer() -> None:
    sat_a = _make_synthetic_omm(91001, "SYNTH-A", mean_anomaly=120.0)
    sat_b = _make_synthetic_omm(91002, "SYNTH-B", mean_anomaly=120.0)

    sats = build_satellites([sat_a, sat_b])
    eph = propagate_ephemeris(
        sats,
        start_utc=FIXED_START,
        horizon_minutes=10,
        step_seconds=60,
    )

    events = screen_conjunctions(eph, alert_km=5.0, watch_km=25.0)
    assert len(events) == 1

    event = events[0]
    assert event["miss_distance_km"] == pytest.approx(0.0, abs=1e-6)
    assert event["rel_speed_km_s"] == pytest.approx(0.0, abs=1e-6)
    assert event["severity"] == "ALERT"


def test_screen_conjunctions_severity_classification_boundaries() -> None:
    # Construct 4 synthetic satellites at a single instant with known positions:
    #   sat0 at (6800, 0, 0) km  -> baseline
    #   sat1 at (6803, 0, 0) km  -> 3.0 km separation  -> ALERT  (<= 5.0 km)
    #   sat2 at (6815, 0, 0) km  -> 15.0 km separation -> WATCH  (5.0 < d <= 25.0 km)
    #   sat3 at (6840, 0, 0) km  -> 40.0 km separation -> excluded (> 25.0 km)
    timestamps = [FIXED_START]
    positions = np.array([
        [[6800.0, 0.0, 0.0]],
        [[6803.0, 0.0, 0.0]],
        [[6815.0, 0.0, 0.0]],
        [[6840.0, 0.0, 0.0]],
    ])
    velocities = np.zeros_like(positions)
    errors = np.zeros((4, 1), dtype=int)
    meta = [
        {"NORAD_CAT_ID": 92000, "OBJECT_NAME": "BASE"},
        {"NORAD_CAT_ID": 92001, "OBJECT_NAME": "ALERT-OBJ"},
        {"NORAD_CAT_ID": 92002, "OBJECT_NAME": "WATCH-OBJ"},
        {"NORAD_CAT_ID": 92003, "OBJECT_NAME": "FAR-OBJ"},
    ]

    eph = {
        "satellites": meta,
        "timestamps": timestamps,
        "positions": positions,
        "velocities": velocities,
        "errors": errors,
    }

    events = screen_conjunctions(eph, alert_km=5.0, watch_km=25.0)
    by_pair = {
        tuple(sorted((ev["primary_norad_id"], ev["secondary_norad_id"]))): ev
        for ev in events
    }

    assert (92000, 92001) in by_pair
    assert by_pair[(92000, 92001)]["severity"] == "ALERT"

    assert (92000, 92002) in by_pair
    assert by_pair[(92000, 92002)]["severity"] == "WATCH"

    # Pairs (92001, 92002) = 12 km (WATCH), (92002, 92003) = 25 km (WATCH at boundary)
    # Any pair > 25 km must be excluded.
    assert (92000, 92003) not in by_pair
    assert (92001, 92003) not in by_pair
