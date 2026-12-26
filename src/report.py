"""Export Gold conjunction reports and run the local orbital-watch pipeline."""

import argparse
import csv
from datetime import datetime, timezone
import json
from numbers import Real
import os
from pathlib import Path
import sqlite3

from src.ingest import fetch_celestrak_gp, promote_bronze_to_silver
from src.propagate import build_satellites, propagate_ephemeris, screen_conjunctions


DOCKED_MAX_DISTANCE_KM = 0.1
DOCKED_MAX_REL_SPEED_KM_S = 0.001


EVENT_FIELDS = (
    "primary_norad_id", "primary_name", "secondary_norad_id", "secondary_name",
    "tca_utc", "miss_distance_km", "rel_speed_km_s", "severity",
)


def is_docked_pair(
    event: dict,
    max_distance_km: float = DOCKED_MAX_DISTANCE_KM,
    max_rel_speed_km_s: float = DOCKED_MAX_REL_SPEED_KM_S,
) -> bool:
    """Classify close, slowly moving pairs using strict distance and speed limits."""
    return (
        float(event["miss_distance_km"]) < max_distance_km
        and float(event["rel_speed_km_s"]) < max_rel_speed_km_s
    )


def _utc_text(value: datetime | str) -> str:
    """Render timestamps in UTC, interpreting naive values as UTC."""
    timestamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc).isoformat()


def _event_counts(events: list[dict]) -> tuple[int, int, float | None]:
    return (
        sum(event["severity"] == "ALERT" for event in events),
        sum(event["severity"] == "WATCH" for event in events),
        min(float(event["miss_distance_km"]) for event in events) if events else None,
    )


def format_alert_summary(
    events: list[dict],
    run_id: str,
    group: str,
    horizon_hours: float = 24.0,
    alert_km: float = 25.0,
    watch_km: float = 100.0,
) -> str:
    """Report the closest dynamic conjunctions and summarize docked pairs."""
    alert_count, watch_count, _ = _event_counts(events)
    docked_events = []
    dynamic_events = []
    for event in events:
        (docked_events if is_docked_pair(event) else dynamic_events).append(event)
    dynamic_alert_count = sum(event["severity"] == "ALERT" for event in dynamic_events)
    docked_alert_count = alert_count - dynamic_alert_count
    rule = "-" * 78
    lines = [
        "=== ORBITAL-WATCH CONJUNCTION REPORT ===",
        rule,
        f"Run ID: {run_id}",
        f"Group: {group}",
        f"Horizon: {horizon_hours} hours",
        f"Thresholds: ALERT <= {alert_km} km | WATCH <= {watch_km} km",
        f"ALERT count: {alert_count} (Dynamic: {dynamic_alert_count} | Docked: {docked_alert_count})",
        f"WATCH count: {watch_count}",
        f"Docked / co-moving pairs filtered: {len(docked_events)}",
        rule,
        "",
    ]
    if not events:
        lines.append("No conjunction events within watch threshold.")
    elif dynamic_events:
        lines.append("Top Dynamic Conjunction Events (closest first):")
        for index, event in enumerate(
            sorted(dynamic_events, key=lambda item: float(item["miss_distance_km"]))[:10], start=1
        ):
            lines.extend([
                f"{index}. {event['primary_name']} (NORAD {event['primary_norad_id']})"
                f" / {event['secondary_name']} (NORAD {event['secondary_norad_id']})",
                f"   TCA UTC: {_utc_text(event['tca_utc'])} | "
                f"Miss distance: {float(event['miss_distance_km']):.3f} km | "
                f"Relative speed: {float(event['rel_speed_km_s']):.3f} km/s | "
                f"Severity: {event['severity']}",
            ])
    else:
        lines.append("No dynamic (non-docked) conjunction events within watch threshold.")
    if docked_events:
        lines.extend(["", f"Docked / Co-Moving Pairs Filtered ({len(docked_events)} total):"])
        for event in docked_events[:5]:
            lines.append(
                f"- {event['primary_name']} ({event['primary_norad_id']}) <-> "
                f"{event['secondary_name']} ({event['secondary_norad_id']})"
            )
        if len(docked_events) > 5:
            lines.append(f"... and {len(docked_events) - 5} more docked pairs.")
    return "\n".join(lines) + "\n"


def export_gold_artifacts(
    events: list[dict],
    ingest_summary: dict,
    run_id: str,
    group: str,
    gold_dir: Path = Path("data/gold"),
    horizon_hours: float = 24.0,
    step_minutes: float = 5.0,
    alert_km: float = 25.0,
    watch_km: float = 100.0,
) -> dict:
    """Write JSON, text, CSV, and idempotent SQLite records for one run."""
    if not run_id or Path(run_id).name != run_id or run_id in (".", ".."):
        raise ValueError("run_id must be a non-empty filename component")
    gold_dir = Path(gold_dir)
    gold_dir.mkdir(parents=True, exist_ok=True)
    alerts_json_path = gold_dir / f"alerts_{run_id}.json"
    alert_text_path = gold_dir / f"alert_summary_{run_id}.txt"
    csv_path = gold_dir / f"conjunctions_{run_id}.csv"
    sqlite_path = gold_dir / "orbital_watch.db"
    generated_at = datetime.now(timezone.utc).isoformat()
    alert_count, watch_count, min_distance = _event_counts(events)
    docked_pair_count = sum(is_docked_pair(event) for event in events)
    dynamic_alert_count = sum(
        event["severity"] == "ALERT" and not is_docked_pair(event) for event in events
    )
    serialized_events = [
        {**event, "tca_utc": _utc_text(event["tca_utc"])} for event in events
    ]
    alert_text = format_alert_summary(events, run_id, group, horizon_hours, alert_km, watch_km)
    alerts_json_path.write_text(json.dumps({
        "run_id": run_id,
        "group": group,
        "generated_at_utc": generated_at,
        "thresholds": {"alert_km": alert_km, "watch_km": watch_km},
        "counts": {
            "alert_count": alert_count,
            "dynamic_alert_count": dynamic_alert_count,
            "docked_pair_count": docked_pair_count,
            "watch_count": watch_count,
            "total_events": len(events),
        },
        "events": serialized_events,
    }, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    alert_text_path.write_text(alert_text, encoding="utf-8")
    with csv_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=("run_id", *EVENT_FIELDS), extrasaction="ignore")
        writer.writeheader()
        writer.writerows({**event, "run_id": run_id} for event in serialized_events)

    connection = sqlite3.connect(sqlite_path)
    try:
        with connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS pipeline_runs (
                    run_id TEXT PRIMARY KEY,
                    executed_at_utc TEXT NOT NULL,
                    satellite_group TEXT NOT NULL,
                    horizon_hours REAL NOT NULL,
                    step_minutes REAL NOT NULL,
                    alert_km REAL NOT NULL,
                    watch_km REAL NOT NULL,
                    total_raw INTEGER NOT NULL,
                    valid_count INTEGER NOT NULL,
                    quarantined_count INTEGER NOT NULL,
                    duplicates_removed INTEGER NOT NULL,
                    alert_count INTEGER NOT NULL,
                    watch_count INTEGER NOT NULL,
                    min_miss_distance_km REAL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS conjunctions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    primary_norad_id INTEGER NOT NULL,
                    primary_name TEXT NOT NULL,
                    secondary_norad_id INTEGER NOT NULL,
                    secondary_name TEXT NOT NULL,
                    tca_utc TEXT NOT NULL,
                    miss_distance_km REAL NOT NULL,
                    rel_speed_km_s REAL NOT NULL,
                    severity TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES pipeline_runs(run_id)
                )
            """)
            connection.execute("DELETE FROM conjunctions WHERE run_id = ?", (run_id,))
            connection.execute("""
                INSERT OR REPLACE INTO pipeline_runs (
                    run_id, executed_at_utc, satellite_group, horizon_hours,
                    step_minutes, alert_km, watch_km, total_raw, valid_count,
                    quarantined_count, duplicates_removed, alert_count,
                    watch_count, min_miss_distance_km
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                run_id, generated_at, group, horizon_hours, step_minutes,
                alert_km, watch_km, ingest_summary.get("total_raw", 0),
                ingest_summary.get("valid_count", 0),
                ingest_summary.get("quarantined_count", 0),
                ingest_summary.get("duplicates_removed", 0),
                alert_count, watch_count, min_distance,
            ))
            connection.executemany("""
                INSERT INTO conjunctions (
                    run_id, primary_norad_id, primary_name, secondary_norad_id,
                    secondary_name, tca_utc, miss_distance_km, rel_speed_km_s, severity
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [
                (run_id, *(event[field] for field in EVENT_FIELDS))
                for event in serialized_events
            ])
    finally:
        connection.close()
    return {
        "run_id": run_id,
        "alerts_json_path": alerts_json_path,
        "alert_text_path": alert_text_path,
        "csv_path": csv_path,
        "sqlite_path": sqlite_path,
        "alert_text": alert_text,
        "alert_count": alert_count,
        "dynamic_alert_count": dynamic_alert_count,
        "docked_pair_count": docked_pair_count,
        "watch_count": watch_count,
        "min_miss_distance_km": min_distance,
    }


def generate_kpi_chart(
    events: list[dict],
    ingest_summary: dict,
    output_path: Path,
    alert_km: float = 25.0,
    watch_km: float = 100.0,
) -> Path:
    """Save catalog quality and closest-approach KPIs as a headless PNG."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig, (quality_ax, events_ax) = plt.subplots(1, 2, figsize=(13, 5), layout="constrained")
    try:
        quality_ax.bar(
            ["Valid", "Quarantined", "Duplicates"],
            [ingest_summary.get(key, 0) for key in
             ("valid_count", "quarantined_count", "duplicates_removed")],
            color=["#238b45", "#cb181d", "#fdae6b"],
        )
        quality_ax.set_title("Catalog data quality")
        quality_ax.set_ylabel("Record count")
        closest = sorted(events, key=lambda event: event["miss_distance_km"])[:10]
        if closest:
            labels = [
                f"{event['primary_norad_id']} / {event['secondary_norad_id']}"
                for event in closest
            ]
            events_ax.barh(
                range(len(closest)), [event["miss_distance_km"] for event in closest],
                tick_label=labels,
                color=["#cb181d" if event["severity"] == "ALERT" else "#fdae6b"
                       for event in closest],
            )
            events_ax.invert_yaxis()
        else:
            events_ax.text(
                0.5, 0.5, "No conjunctions within watch threshold",
                ha="center", va="center", transform=events_ax.transAxes,
                bbox={"facecolor": "white", "edgecolor": "none"}, zorder=5,
            )
            events_ax.set_yticks([])
        events_ax.axvline(alert_km, color="#cb181d", linestyle="--", label=f"Alert: {alert_km:g} km")
        events_ax.axvline(watch_km, color="#636363", linestyle="--", label=f"Watch: {watch_km:g} km")
        events_ax.set_xlim(left=0)
        events_ax.set_title("Closest conjunctions")
        events_ax.set_xlabel("Miss distance (km)")
        events_ax.legend(loc="upper right")
        fig.savefig(output_path, format="png", dpi=150)
    finally:
        plt.close(fig)
    return output_path


def log_mlflow_run(
    run_id: str,
    params: dict,
    metrics: dict,
    artifact_paths: list[Path],
    tracking_dir: Path = Path("mlruns"),
    experiment_name: str = "orbital-watch",
) -> str:
    """Record parameters, numeric metrics, and existing artifacts in local MLflow."""
    import mlflow

    # Newer MLflow releases require an opt-in for the local filesystem backend.
    os.environ.setdefault("MLFLOW_ALLOW_FILE_STORE", "true")
    mlflow.set_tracking_uri(Path(tracking_dir).resolve().as_uri())
    mlflow.set_experiment(experiment_name)
    with mlflow.start_run(run_name=run_id) as active_run:
        mlflow.log_params(params)
        mlflow.log_metrics({
            key: float(value) for key, value in metrics.items()
            if isinstance(value, Real) and not isinstance(value, bool)
        })
        for artifact_path in artifact_paths:
            artifact_path = Path(artifact_path)
            if artifact_path.is_file():
                mlflow.log_artifact(str(artifact_path))
        return active_run.info.run_id


def run_pipeline(
    group: str = "stations",
    data_dir: Path = Path("data"),
    horizon_hours: float = 24.0,
    step_minutes: float = 5.0,
    alert_km: float = 25.0,
    watch_km: float = 100.0,
    force_refresh: bool = False,
    enable_mlflow: bool = True,
    mlruns_dir: Path = Path("mlruns"),
) -> dict:
    """Fetch, validate, propagate, screen, and export a complete local run."""
    data_dir = Path(data_dir)
    raw_records, bronze_path, from_cache = fetch_celestrak_gp(
        group=group, bronze_dir=data_dir / "bronze", force_refresh=force_refresh,
    )
    ingest_summary = promote_bronze_to_silver(raw_records, silver_dir=data_dir / "silver")
    run_id = ingest_summary["run_id"]
    satellites = build_satellites(ingest_summary["silver_records"])
    ephemeris = propagate_ephemeris(
        satellites, start_utc=datetime.now(timezone.utc),
        horizon_hours=horizon_hours, step_minutes=step_minutes,
    )
    events = screen_conjunctions(ephemeris, alert_km=alert_km, watch_km=watch_km)
    gold = export_gold_artifacts(
        events, ingest_summary, run_id, group, gold_dir=data_dir / "gold",
        horizon_hours=horizon_hours, step_minutes=step_minutes,
        alert_km=alert_km, watch_km=watch_km,
    )
    chart_path = generate_kpi_chart(
        events, ingest_summary, data_dir / "gold" / f"kpi_{run_id}.png",
        alert_km=alert_km, watch_km=watch_km,
    )
    summary = {
        **gold,
        "group": group,
        "from_cache": from_cache,
        "valid_count": ingest_summary["valid_count"],
        "quarantined_count": ingest_summary["quarantined_count"],
        "chart_path": chart_path,
        "mlflow_run_id": None,
    }
    if enable_mlflow:
        summary["mlflow_run_id"] = log_mlflow_run(
            run_id,
            params={
                "group": group, "horizon_hours": horizon_hours,
                "step_minutes": step_minutes, "alert_km": alert_km,
                "watch_km": watch_km, "from_cache": from_cache,
            },
            metrics={
                **{key: ingest_summary[key] for key in
                   ("total_raw", "valid_count", "quarantined_count", "duplicates_removed")},
                **{key: gold[key] for key in
                   ("alert_count", "watch_count", "min_miss_distance_km")},
            },
            artifact_paths=[
                bronze_path, ingest_summary["silver_path"], ingest_summary["quarantine_path"],
                gold["alerts_json_path"], gold["alert_text_path"], gold["csv_path"],
                gold["sqlite_path"], chart_path,
            ],
            tracking_dir=mlruns_dir,
        )
    return {key: str(value) if isinstance(value, Path) else value for key, value in summary.items()}


def main() -> None:
    """Run the pipeline using CLI options and print a JSON summary."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", default="stations")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--horizon-hours", type=float, default=24.0)
    parser.add_argument("--step-minutes", type=float, default=5.0)
    parser.add_argument("--alert-km", type=float, default=25.0)
    parser.add_argument("--watch-km", type=float, default=100.0)
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--no-mlflow", action="store_true")
    parser.add_argument("--mlruns-dir", type=Path, default=Path("mlruns"))
    args = parser.parse_args()
    summary = run_pipeline(
        group=args.group, data_dir=args.data_dir, horizon_hours=args.horizon_hours,
        step_minutes=args.step_minutes, alert_km=args.alert_km, watch_km=args.watch_km,
        force_refresh=args.force_refresh, enable_mlflow=not args.no_mlflow,
        mlruns_dir=args.mlruns_dir,
    )
    print(json.dumps(summary, allow_nan=False))


if __name__ == "__main__":
    main()
