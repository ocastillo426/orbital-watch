"""Propagate Silver OMM orbits in TEME and screen sampled close approaches."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import logging
import math
from pathlib import Path

import numpy as np
from sgp4 import omm
from sgp4.api import SGP4_ERRORS, Satrec, jday


def build_satellites(silver_records: list[dict]) -> list[tuple[dict, Satrec]]:
    """Initialize usable satellites, logging and skipping invalid Silver records."""
    satellites: list[tuple[dict, Satrec]] = []
    for record in silver_records:
        try:
            sat = Satrec()
            omm.initialize(sat, record)
            if sat.error != 0:
                raise ValueError(
                    f"SGP4 error {sat.error}: "
                    f"{SGP4_ERRORS.get(sat.error, 'unknown propagation error')}"
                )
        except Exception as exc:
            catalog_id = record.get("NORAD_CAT_ID", "unknown") if isinstance(record, dict) else "unknown"
            logging.getLogger(__name__).warning(
                "Skipping NORAD %s: initialization failed: %s", catalog_id, exc
            )
            continue
        satellites.append((record, sat))
    return satellites


def propagate_ephemeris(
    satellites: list[tuple[dict, Satrec]],
    start_utc: datetime,
    horizon_hours: float = 24.0,
    step_minutes: float = 5.0,
) -> dict:
    """Sample TEME states from start through the horizon, including aligned endpoints.

    Naive start times are interpreted as UTC. An invalid position or velocity
    masks the entire satellite state at that instant, leaving other states intact.
    """
    if not math.isfinite(horizon_hours) or horizon_hours < 0:
        raise ValueError("horizon_hours must be finite and non-negative")
    if not math.isfinite(step_minutes) or step_minutes <= 0:
        raise ValueError("step_minutes must be finite and greater than zero")
    start = (
        start_utc.replace(tzinfo=timezone.utc)
        if start_utc.tzinfo is None
        else start_utc.astimezone(timezone.utc)
    )
    horizon_seconds = horizon_hours * 3600.0
    step_seconds = step_minutes * 60.0
    if not math.isfinite(horizon_seconds) or not math.isfinite(step_seconds):
        raise ValueError("horizon and step must be representable in seconds")
    # Allow rounding at mathematically aligned endpoints without adding a step
    # beyond a horizon that is not an exact multiple of the cadence.
    steps = math.floor(math.nextafter(horizon_seconds / step_seconds, math.inf))
    timestamps = [start + timedelta(seconds=i * step_seconds) for i in range(steps + 1)]
    norad_ids = np.array([int(rec["NORAD_CAT_ID"]) for rec, _ in satellites], dtype=np.int64)
    names = [str(rec["OBJECT_NAME"]) for rec, _ in satellites]
    shape = (len(timestamps), len(satellites), 3)
    positions = np.full(shape, np.nan, dtype=float)
    velocities = np.full(shape, np.nan, dtype=float)
    errors: list[dict] = []

    for time_index, timestamp in enumerate(timestamps):
        jd, fraction = jday(
            timestamp.year, timestamp.month, timestamp.day,
            timestamp.hour, timestamp.minute,
            timestamp.second + timestamp.microsecond / 1_000_000,
        )
        for sat_index, (_, sat) in enumerate(satellites):
            error, position, velocity = sat.sgp4(jd, fraction)
            if error != 0:
                errors.append({
                    "norad_id": int(norad_ids[sat_index]),
                    "name": names[sat_index],
                    "timestamp_utc": timestamp,
                    "error_code": int(error),
                    "error_message": SGP4_ERRORS.get(error, "unknown propagation error"),
                })
                continue
            if np.isfinite(position).all() and np.isfinite(velocity).all():
                positions[time_index, sat_index] = position
                velocities[time_index, sat_index] = velocity

    return {
        "timestamps_utc": timestamps,
        "norad_ids": norad_ids,
        "names": names,
        "positions_km": positions,
        "velocities_km_s": velocities,
        "propagation_errors": errors,
    }


def screen_conjunctions(
    ephemeris: dict,
    alert_km: float = 25.0,
    watch_km: float = 100.0,
) -> list[dict]:
    """Return each pair's closest valid sampled approach within the watch radius.

    TCA is a grid timestamp, without interpolation between propagation samples.
    Equal-distance samples use the first timestamp in the ephemeris.
    """
    if not math.isfinite(alert_km) or not math.isfinite(watch_km) or not 0 <= alert_km <= watch_km:
        raise ValueError("thresholds must be finite and satisfy 0 <= alert_km <= watch_km")
    positions = np.asarray(ephemeris["positions_km"], dtype=float)
    velocities = np.asarray(ephemeris["velocities_km_s"], dtype=float)
    timestamps = ephemeris["timestamps_utc"]
    norad_ids = ephemeris["norad_ids"]
    names = ephemeris["names"]
    if positions.ndim != 3 or positions.shape[2] != 3 or velocities.shape != positions.shape:
        raise ValueError("positions and velocities must have matching (T, N, 3) shapes")
    time_count, satellite_count, _ = positions.shape
    if len(timestamps) != time_count or len(norad_ids) != satellite_count or len(names) != satellite_count:
        raise ValueError("ephemeris metadata must match the state array dimensions")
    if time_count == 0 or satellite_count < 2:
        return []

    primary, secondary = np.triu_indices(satellite_count, k=1)
    with np.errstate(invalid="ignore", over="ignore"):
        distances = np.linalg.norm(positions[:, primary] - positions[:, secondary], axis=2)
        speeds = np.linalg.norm(velocities[:, primary] - velocities[:, secondary], axis=2)
    usable = np.isfinite(distances) & np.isfinite(speeds)
    # Inf excludes invalid samples and all-invalid pairs without nanargmin warnings.
    distances = np.where(usable, distances, np.inf)
    closest_times = np.argmin(distances, axis=0)
    pair_indices = np.arange(len(primary))
    minima = distances[closest_times, pair_indices]
    events: list[dict] = []
    for pair_index in np.flatnonzero(minima <= watch_km):
        i, j = int(primary[pair_index]), int(secondary[pair_index])
        time_index = int(closest_times[pair_index])
        distance = float(minima[pair_index])
        events.append({
            "primary_norad_id": int(norad_ids[i]),
            "primary_name": names[i],
            "secondary_norad_id": int(norad_ids[j]),
            "secondary_name": names[j],
            "tca_utc": timestamps[time_index],
            "miss_distance_km": distance,
            "rel_speed_km_s": float(speeds[time_index, pair_index]),
            "severity": "ALERT" if distance <= alert_km else "WATCH",
        })
    events.sort(key=lambda event: event["miss_distance_km"])
    return events


def main() -> None:
    """Screen a Silver catalog and print a JSON summary with the five nearest events."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--silver-file", type=Path)
    parser.add_argument("--horizon-hours", type=float, default=24.0)
    parser.add_argument("--step-minutes", type=float, default=5.0)
    parser.add_argument("--alert-km", type=float, default=25.0)
    parser.add_argument("--watch-km", type=float, default=100.0)
    args = parser.parse_args()
    silver_file = args.silver_file
    if silver_file is None:
        catalogs = [p for p in Path("data/silver").glob("catalog_*.json") if p.is_file()]
        if not catalogs:
            parser.error("No data/silver/catalog_*.json found; provide --silver-file")
        silver_file = max(catalogs, key=lambda p: (p.stat().st_mtime_ns, p.name))
    try:
        records = json.loads(silver_file.read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise ValueError("Silver catalog must be a JSON list")
        satellites = build_satellites(records)
        ephemeris = propagate_ephemeris(
            satellites, datetime.now(timezone.utc), args.horizon_hours, args.step_minutes
        )
        events = screen_conjunctions(ephemeris, args.alert_km, args.watch_km)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps({
        "silver_file": str(silver_file),
        "total_records": len(records),
        "satellite_count": len(satellites),
        "skipped_count": len(records) - len(satellites),
        "timestamp_count": len(ephemeris["timestamps_utc"]),
        "propagation_error_count": len(ephemeris["propagation_errors"]),
        "conjunction_count": len(events),
        "alert_count": sum(event["severity"] == "ALERT" for event in events),
        "watch_count": sum(event["severity"] == "WATCH" for event in events),
        "top_events": [
            {**event, "tca_utc": event["tca_utc"].isoformat()}
            for event in events[:5]
        ],
    }, allow_nan=False))


if __name__ == "__main__":
    main()
