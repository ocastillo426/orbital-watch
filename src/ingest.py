"""Fetch immutable CelesTrak Bronze data and validate it for Silver use."""

import argparse
from datetime import datetime, timedelta, timezone
from glob import escape
import json
import math
from pathlib import Path
import re
import time
from uuid import uuid4

import requests
from sgp4 import omm
from sgp4.api import Satrec


CELESTRAK_BASE_URL = "https://celestrak.org/NORAD/elements/gp.php"
DEFAULT_CACHE_TTL_SECONDS = 7200
DEFAULT_MAX_EPOCH_AGE_DAYS = 14
REQUIRED_OMM_FIELDS = (
    "OBJECT_NAME", "OBJECT_ID", "EPOCH", "MEAN_MOTION", "ECCENTRICITY",
    "INCLINATION", "RA_OF_ASC_NODE", "ARG_OF_PERICENTER", "MEAN_ANOMALY",
    "EPHEMERIS_TYPE", "CLASSIFICATION_TYPE", "NORAD_CAT_ID", "ELEMENT_SET_NO",
    "REV_AT_EPOCH", "BSTAR", "MEAN_MOTION_DOT", "MEAN_MOTION_DDOT",
)


def _as_utc(value: datetime) -> datetime:
    """Interpret naive datetimes as UTC and convert aware datetimes to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def fetch_celestrak_gp(
    group: str = "stations",
    bronze_dir: Path = Path("data/bronze"),
    cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
    force_refresh: bool = False,
    timeout: int = 15,
) -> tuple[list[dict], Path, bool]:
    """Return a fresh cached catalog or fetch and preserve the raw response."""
    if not group or not re.fullmatch(r"[A-Za-z0-9_-]+", group):
        raise ValueError("group must contain only letters, digits, underscores, or hyphens")
    bronze_dir = Path(bronze_dir)
    candidates = [p for p in bronze_dir.glob(f"{escape(group)}_*.json") if p.is_file()]
    if candidates and not force_refresh:
        cached_path = max(candidates, key=lambda p: p.stat().st_mtime)
        if time.time() - cached_path.stat().st_mtime < cache_ttl_seconds:
            try:
                records = json.loads(cached_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            else:
                if isinstance(records, list):
                    return records, cached_path, True

    response = requests.get(
        CELESTRAK_BASE_URL,
        params={"GROUP": group, "FORMAT": "json"},
        headers={
            "User-Agent": "orbital-watch/0.1 (github.com/ocastillo426/orbital-watch)"
        },
        timeout=timeout,
    )
    response.raise_for_status()
    payload = response.text
    if payload.strip() == "No GP data found":
        raise ValueError(f"No GP data found for CelesTrak group {group!r}")
    try:
        records = json.loads(payload)
    except ValueError as exc:
        raise ValueError("CelesTrak response is not a valid JSON list") from exc
    if not isinstance(records, list):
        raise ValueError("CelesTrak response must be a JSON list")

    bronze_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc)
    while True:
        bronze_path = bronze_dir / f"{group}_{timestamp:%Y%m%dT%H%M%SZ}.json"
        try:
            # Exclusive creation preserves previous snapshots, even within one second.
            with bronze_path.open("x", encoding="utf-8", newline="") as stream:
                stream.write(payload)
        except FileExistsError:
            timestamp += timedelta(seconds=1)
        else:
            return records, bronze_path, False


def validate_omm_record(
    record: object,
    now_utc: datetime | None = None,
    max_epoch_age_days: int = DEFAULT_MAX_EPOCH_AGE_DAYS,
) -> tuple[dict | None, list[str]]:
    """Normalize one OMM record, collecting every field error before SGP4 init."""
    if not isinstance(record, dict):
        return None, ["Record must be a dictionary"]

    normalized = record.copy()
    reasons: list[str] = []
    for field in REQUIRED_OMM_FIELDS:
        if field not in record or record[field] is None:
            reasons.append(f"{field} is required and must not be None")

    for field in ("OBJECT_NAME", "OBJECT_ID"):
        if record.get(field) is None:
            continue
        value = record[field]
        if not isinstance(value, str) or not value.strip():
            reasons.append(f"{field} must be a non-empty string")
        else:
            normalized[field] = value.strip()

    catalog_id = record.get("NORAD_CAT_ID")
    if catalog_id is not None:
        if isinstance(catalog_id, str) and re.fullmatch(r"[0-9]+", catalog_id.strip()):
            try:
                catalog_id = int(catalog_id.strip())
            except ValueError:
                catalog_id = None
        if isinstance(catalog_id, bool) or not isinstance(catalog_id, int) or catalog_id <= 0:
            reasons.append("NORAD_CAT_ID must be a positive integer (not a boolean)")
        else:
            normalized["NORAD_CAT_ID"] = catalog_id

    if record.get("EPOCH") is not None:
        try:
            epoch_value = record["EPOCH"]
            if not isinstance(epoch_value, str):
                raise ValueError("timestamp must be a string")
            epoch = _as_utc(datetime.fromisoformat(epoch_value.strip()))
        except (TypeError, ValueError, OverflowError):
            reasons.append("EPOCH must be an ISO-8601 datetime")
        else:
            now = _as_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
            age_days = (now - epoch).total_seconds() / 86400
            if age_days > max_epoch_age_days:
                reasons.append(f"EPOCH is older than {max_epoch_age_days} days")
            if age_days < -2:
                reasons.append("EPOCH is more than 2 days in the future")
            normalized["EPOCH"] = epoch.replace(tzinfo=None).isoformat(timespec="microseconds")

    for field in (
        "ECCENTRICITY", "INCLINATION", "MEAN_MOTION", "RA_OF_ASC_NODE",
        "ARG_OF_PERICENTER", "MEAN_ANOMALY", "BSTAR", "MEAN_MOTION_DOT",
        "MEAN_MOTION_DDOT",
    ):
        if record.get(field) is None:
            continue
        try:
            if isinstance(record[field], bool):
                raise ValueError("booleans are not orbital numbers")
            value = float(record[field])
        except (TypeError, ValueError, OverflowError):
            reasons.append(f"{field} must be a finite float")
            continue
        if not math.isfinite(value):
            reasons.append(f"{field} must be finite")
            continue
        normalized[field] = value
        if field == "ECCENTRICITY" and not 0.0 <= value < 1.0:
            reasons.append("ECCENTRICITY must satisfy 0 <= value < 1")
        elif field == "INCLINATION" and not 0.0 <= value <= 180.0:
            reasons.append("INCLINATION must satisfy 0 <= value <= 180")
        elif field == "MEAN_MOTION" and value <= 0.0:
            reasons.append("MEAN_MOTION must be greater than 0")
        elif field in ("RA_OF_ASC_NODE", "ARG_OF_PERICENTER", "MEAN_ANOMALY") and not 0.0 <= value <= 360.0:
            reasons.append(f"{field} must satisfy 0 <= value <= 360")

    if not reasons:
        try:
            sat = Satrec()
            omm.initialize(sat, normalized)
            if sat.error != 0:
                reasons.append(f"SGP4 initialization failed with error code {sat.error}")
        except Exception as exc:
            reasons.append(f"SGP4 initialization failed: {exc}")
    return (None, reasons) if reasons else (normalized, [])


def promote_bronze_to_silver(
    raw_records: list[dict],
    silver_dir: Path = Path("data/silver"),
    run_id: str | None = None,
    now_utc: datetime | None = None,
    max_epoch_age_days: int = DEFAULT_MAX_EPOCH_AGE_DAYS,
) -> dict:
    """Validate all rows, retain the newest orbit per catalog ID, and quarantine errors."""
    now = _as_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if run_id is None:
        run_id = f"{now:%Y%m%dT%H%M%SZ}_{uuid4().hex}"
    if not run_id or Path(run_id).name != run_id or run_id in (".", ".."):
        raise ValueError("run_id must be a non-empty filename component")

    by_catalog_id: dict[int, dict] = {}
    quarantined: list[dict] = []
    duplicates_removed = 0
    for raw_record in raw_records:
        normalized, reasons = validate_omm_record(raw_record, now, max_epoch_age_days)
        if normalized is None:
            quarantined.append({"record": raw_record, "reasons": reasons})
            continue
        catalog_id = normalized["NORAD_CAT_ID"]
        previous = by_catalog_id.get(catalog_id)
        if previous is not None:
            duplicates_removed += 1
            if datetime.fromisoformat(normalized["EPOCH"]) <= datetime.fromisoformat(previous["EPOCH"]):
                continue
        by_catalog_id[catalog_id] = normalized

    silver_records = list(by_catalog_id.values())
    silver_dir = Path(silver_dir)
    silver_dir.mkdir(parents=True, exist_ok=True)
    silver_path = silver_dir / f"catalog_{run_id}.json"
    quarantine_path = silver_dir / f"quarantine_{run_id}.json"
    for output_path, entries in ((silver_path, silver_records), (quarantine_path, quarantined)):
        output_path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    return {
        "run_id": run_id,
        "total_raw": len(raw_records),
        "valid_count": len(silver_records),
        "quarantined_count": len(quarantined),
        "duplicates_removed": duplicates_removed,
        "silver_path": silver_path,
        "quarantine_path": quarantine_path,
        "silver_records": silver_records,
        "quarantined_records": quarantined,
    }


def main() -> None:
    """Run the Bronze-to-Silver pipeline and print its compact JSON summary."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", default="stations")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--max-age-days", type=int, default=DEFAULT_MAX_EPOCH_AGE_DAYS)
    parser.add_argument("--force-refresh", action="store_true")
    args = parser.parse_args()
    records, _, _ = fetch_celestrak_gp(
        group=args.group,
        bronze_dir=args.data_dir / "bronze",
        force_refresh=args.force_refresh,
    )
    summary = promote_bronze_to_silver(
        records,
        silver_dir=args.data_dir / "silver",
        max_epoch_age_days=args.max_age_days,
    )
    print(json.dumps({
        key: str(value) if isinstance(value, Path) else value
        for key, value in summary.items()
        if key not in ("silver_records", "quarantined_records")
    }))


if __name__ == "__main__":
    main()
