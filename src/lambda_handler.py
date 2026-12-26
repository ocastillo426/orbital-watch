"""Run the Medallion pipeline in AWS Lambda with optional S3 and SNS outputs."""

from datetime import datetime, timezone
import os
from pathlib import Path

from src.ingest import fetch_celestrak_gp, promote_bronze_to_silver
from src.propagate import build_satellites, propagate_ephemeris, screen_conjunctions
from src.report import export_gold_artifacts


def _parse_bool(value: object) -> bool:
    """Accept JSON booleans and common string representations of true."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


def execute_lambda_run(
    event: dict | None = None,
    *,
    s3_client=None,
    sns_client=None,
    data_dir: Path | None = None,
) -> dict:
    """Execute one run and return a JSON-serializable delivery summary."""
    event = event or {}
    group = event.get("group") or os.getenv("SATELLITE_GROUP", "stations")
    horizon_hours = float(event.get("horizon_hours", os.getenv("HORIZON_HOURS", "24.0")))
    step_minutes = float(event.get("step_minutes", os.getenv("STEP_MINUTES", "5.0")))
    alert_km = float(event.get("alert_km", os.getenv("ALERT_KM", "25.0")))
    watch_km = float(event.get("watch_km", os.getenv("WATCH_KM", "100.0")))
    s3_bucket = (event.get("s3_bucket") if "s3_bucket" in event else os.getenv("S3_BUCKET", "")) or ""
    sns_topic_arn = (
        event.get("sns_topic_arn") if "sns_topic_arn" in event else os.getenv("SNS_TOPIC_ARN", "")
    ) or ""
    notify_always = (
        _parse_bool(event.get("notify_always"))
        if "notify_always" in event
        else os.getenv("NOTIFY_ALWAYS", "false").lower() == "true"
    )
    suppress_docked_alerts = (
        _parse_bool(event.get("suppress_docked_alerts"))
        if "suppress_docked_alerts" in event
        else os.getenv("SUPPRESS_DOCKED_ALERTS", "false").lower() == "true"
    )
    force_refresh = _parse_bool(event.get("force_refresh", False))
    work_dir = Path(data_dir) if data_dir is not None else Path("/tmp/orbital-watch-data")

    raw_records, bronze_path, from_cache = fetch_celestrak_gp(
        group=group, bronze_dir=work_dir / "bronze", force_refresh=force_refresh,
    )
    ingest_summary = promote_bronze_to_silver(raw_records, silver_dir=work_dir / "silver")
    satellites = build_satellites(ingest_summary["silver_records"])
    ephemeris = propagate_ephemeris(
        satellites, start_utc=datetime.now(timezone.utc),
        horizon_hours=horizon_hours, step_minutes=step_minutes,
    )
    events = screen_conjunctions(ephemeris, alert_km=alert_km, watch_km=watch_km)
    gold = export_gold_artifacts(
        events, ingest_summary, run_id=ingest_summary["run_id"], group=group,
        gold_dir=work_dir / "gold", horizon_hours=horizon_hours,
        step_minutes=step_minutes, alert_km=alert_km, watch_km=watch_km,
    )

    uploaded_s3_keys: list[str] = []
    if s3_bucket:
        if s3_client is None:
            import boto3

            s3_client = boto3.client("s3")
        artifacts = [
            ("bronze", bronze_path),
            ("silver", ingest_summary["silver_path"]),
            ("silver", ingest_summary["quarantine_path"]),
            ("gold", gold["alerts_json_path"]),
            ("gold", gold["alert_text_path"]),
            ("gold", gold["csv_path"]),
        ]
        for layer, local_path in artifacts:
            local_path = Path(local_path)
            s3_key = f"{layer}/{local_path.name}"
            s3_client.upload_file(str(local_path), s3_bucket, s3_key)
            uploaded_s3_keys.append(s3_key)

    sns_published = False
    sns_message_id = None
    trigger_alert_count = gold["dynamic_alert_count"] if suppress_docked_alerts else gold["alert_count"]
    if sns_topic_arn and (trigger_alert_count > 0 or notify_always):
        if sns_client is None:
            import boto3

            sns_client = boto3.client("sns")
        subject = (
            f"[orbital-watch] {group}: {gold['dynamic_alert_count']} DYN ALERT / "
            f"{gold['watch_count']} WATCH ({gold['docked_pair_count']} docked)"
        )[:100]
        resp = sns_client.publish(
            TopicArn=sns_topic_arn, Subject=subject, Message=gold["alert_text"],
        )
        sns_published = True
        sns_message_id = resp.get("MessageId") if isinstance(resp, dict) else None

    return {
        "run_id": ingest_summary["run_id"],
        "group": group,
        "from_cache": from_cache,
        "valid_count": ingest_summary["valid_count"],
        "quarantined_count": ingest_summary["quarantined_count"],
        "alert_count": gold["alert_count"],
        "dynamic_alert_count": gold["dynamic_alert_count"],
        "docked_pair_count": gold["docked_pair_count"],
        "watch_count": gold["watch_count"],
        "min_miss_distance_km": gold["min_miss_distance_km"],
        "uploaded_s3_keys": uploaded_s3_keys,
        "sns_published": sns_published,
        "sns_message_id": sns_message_id,
    }


def lambda_handler(event: dict | None, context: object | None = None) -> dict:
    """Expose the pipeline through the AWS Lambda handler contract."""
    result = execute_lambda_run(event)
    return {"statusCode": 200, "body": result}
