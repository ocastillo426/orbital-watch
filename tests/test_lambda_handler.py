"""Offline unit tests for the AWS Lambda handler (src.lambda_handler)."""

from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from src import lambda_handler as lh

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "valid_omm_sample.json"
TEST_BUCKET = "test-bucket"
TEST_TOPIC_ARN = "arn:aws:sns:us-west-2:123456789012:orbital-alerts"


class FakeS3Client:
    """Minimal in-memory stand-in for a boto3 S3 client."""

    def __init__(self) -> None:
        self.uploads: list[dict] = []

    def upload_file(self, filename: str, bucket: str, key: str, **kwargs) -> None:
        self.uploads.append({"filename": filename, "bucket": bucket, "key": key, **kwargs})


class FakeSNSClient:
    """Minimal in-memory stand-in for a boto3 SNS client."""

    def __init__(self, message_id: str = "fake-msg-001") -> None:
        self.message_id = message_id
        self.messages: list[dict] = []

    def publish(self, *, TopicArn: str, Message: str, Subject: str = "", **kwargs) -> dict:
        self.messages.append(
            {"TopicArn": TopicArn, "Message": Message, "Subject": Subject, **kwargs}
        )
        return {"MessageId": self.message_id}


def _colocated_omm_records() -> list[dict]:
    """Return two valid OMM records on identical orbits with distinct catalog IDs."""
    epoch = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
    base = {
        "EPOCH": epoch,
        "MEAN_MOTION": 15.49815342,
        "ECCENTRICITY": 0.0006703,
        "INCLINATION": 51.6416,
        "RA_OF_ASC_NODE": 247.4627,
        "ARG_OF_PERICENTER": 130.536,
        "MEAN_ANOMALY": 325.0288,
        "EPHEMERIS_TYPE": 0,
        "CLASSIFICATION_TYPE": "U",
        "ELEMENT_SET_NO": 999,
        "REV_AT_EPOCH": 59842,
        "BSTAR": 0.00016717,
        "MEAN_MOTION_DOT": 8.912e-05,
        "MEAN_MOTION_DDOT": 0,
    }
    return [
        {**base, "OBJECT_NAME": "SAT-ALPHA", "OBJECT_ID": "2026-001A", "NORAD_CAT_ID": 90001},
        {**base, "OBJECT_NAME": "SAT-BETA", "OBJECT_ID": "2026-001B", "NORAD_CAT_ID": 90002},
    ]


def _write_offline_bronze(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, records: list[dict]
) -> Path:
    """Write records to tmp_path/bronze/stations_test.json and stub fetch_celestrak_gp."""
    bronze_path = tmp_path / "bronze" / "stations_test.json"
    bronze_path.parent.mkdir(parents=True, exist_ok=True)
    bronze_path.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")

    def _fake_fetch(**kwargs) -> tuple[list[dict], Path, bool]:
        return records, bronze_path, False

    monkeypatch.setattr(lh, "fetch_celestrak_gp", _fake_fetch)
    return bronze_path


def test_execute_lambda_run_uploads_medallion_and_publishes_sns_on_alert(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_offline_bronze(monkeypatch, tmp_path, _colocated_omm_records())
    fake_s3 = FakeS3Client()
    fake_sns = FakeSNSClient(message_id="msg-alert-123")

    result = lh.execute_lambda_run(
        {
            "group": "stations",
            "s3_bucket": TEST_BUCKET,
            "sns_topic_arn": TEST_TOPIC_ARN,
            "horizon_hours": 1.0,
            "step_seconds": 300,
            "alert_km": 5.0,
            "watch_km": 25.0,
        },
        s3_client=fake_s3,
        sns_client=fake_sns,
        data_dir=tmp_path,
    )

    assert result["valid_count"] == 2
    assert result["quarantined_count"] == 0
    assert result["alert_count"] >= 1
    assert result["from_cache"] is False

    uploaded_keys = result["uploaded_s3_keys"]
    assert len(uploaded_keys) == 6
    assert len(fake_s3.uploads) == 6
    assert all(upload["bucket"] == TEST_BUCKET for upload in fake_s3.uploads)
    assert sum(1 for key in uploaded_keys if key.startswith("bronze/")) == 1
    assert sum(1 for key in uploaded_keys if key.startswith("silver/")) == 2
    assert sum(1 for key in uploaded_keys if key.startswith("gold/")) == 3

    assert result["sns_published"] is True
    assert result["sns_message_id"] == "msg-alert-123"
    assert len(fake_sns.messages) == 1
    published = fake_sns.messages[0]
    assert published["TopicArn"] == TEST_TOPIC_ARN
    assert len(published["Subject"]) <= 100
    assert result["run_id"] in published["Message"]


def test_execute_lambda_run_skips_sns_when_no_alerts_unless_notify_always(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sample_records = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))[:2]
    _write_offline_bronze(monkeypatch, tmp_path, sample_records)

    fake_sns_quiet = FakeSNSClient(message_id="msg-quiet")
    quiet_result = lh.execute_lambda_run(
        {
            "group": "stations",
            "sns_topic_arn": TEST_TOPIC_ARN,
            "horizon_hours": 1.0,
            "step_seconds": 300,
            "alert_km": 0.1,
            "watch_km": 0.2,
            "notify_always": False,
        },
        s3_client=FakeS3Client(),
        sns_client=fake_sns_quiet,
        data_dir=tmp_path,
    )
    assert quiet_result["alert_count"] == 0
    assert quiet_result["sns_published"] is False
    assert fake_sns_quiet.messages == []

    fake_sns_always = FakeSNSClient(message_id="msg-always")
    always_result = lh.execute_lambda_run(
        {
            "group": "stations",
            "sns_topic_arn": TEST_TOPIC_ARN,
            "horizon_hours": 1.0,
            "step_seconds": 300,
            "alert_km": 0.1,
            "watch_km": 0.2,
            "notify_always": True,
        },
        s3_client=FakeS3Client(),
        sns_client=fake_sns_always,
        data_dir=tmp_path,
    )
    assert always_result["alert_count"] == 0
    assert always_result["sns_published"] is True
    assert always_result["sns_message_id"] == "msg-always"
    assert len(fake_sns_always.messages) == 1


def test_execute_lambda_run_skips_aws_clients_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("S3_BUCKET", raising=False)
    monkeypatch.delenv("SNS_TOPIC_ARN", raising=False)
    sample_records = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))[:2]
    _write_offline_bronze(monkeypatch, tmp_path, sample_records)

    result = lh.execute_lambda_run(
        {
            "group": "stations",
            "horizon_hours": 1.0,
            "step_seconds": 300,
        },
        data_dir=tmp_path,
    )

    assert result["uploaded_s3_keys"] == []
    assert result["sns_published"] is False


def test_lambda_handler_wraps_result_in_200_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = {
        "run_id": "test-run-001",
        "group": "stations",
        "from_cache": False,
        "valid_count": 2,
        "quarantined_count": 0,
        "alert_count": 0,
        "watch_count": 0,
        "min_miss_distance_km": 42.0,
        "uploaded_s3_keys": [],
        "sns_published": False,
        "sns_message_id": None,
    }
    captured: list[dict] = []

    def _fake_execute(event=None, **kwargs) -> dict:
        captured.append(event)
        return expected

    monkeypatch.setattr(lh, "execute_lambda_run", _fake_execute)

    response = lh.lambda_handler({"group": "stations"}, None)
    assert response == {"statusCode": 200, "body": expected}
    assert captured == [{"group": "stations"}]


def test_execute_lambda_run_suppresses_sns_for_docked_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_offline_bronze(monkeypatch, tmp_path, _colocated_omm_records())

    fake_sns_suppressed = FakeSNSClient(message_id="msg-suppressed")
    suppressed_result = lh.execute_lambda_run(
        {
            "group": "stations",
            "sns_topic_arn": TEST_TOPIC_ARN,
            "horizon_hours": 1.0,
            "step_seconds": 300,
            "alert_km": 5.0,
            "watch_km": 25.0,
            "suppress_docked_alerts": True,
            "notify_always": False,
        },
        s3_client=FakeS3Client(),
        sns_client=fake_sns_suppressed,
        data_dir=tmp_path,
    )
    assert suppressed_result["docked_pair_count"] >= 1
    assert suppressed_result["dynamic_alert_count"] == 0
    assert suppressed_result["sns_published"] is False
    assert fake_sns_suppressed.messages == []

    fake_sns_always = FakeSNSClient(message_id="msg-always-docked")
    always_result = lh.execute_lambda_run(
        {
            "group": "stations",
            "sns_topic_arn": TEST_TOPIC_ARN,
            "horizon_hours": 1.0,
            "step_seconds": 300,
            "alert_km": 5.0,
            "watch_km": 25.0,
            "suppress_docked_alerts": True,
            "notify_always": True,
        },
        s3_client=FakeS3Client(),
        sns_client=fake_sns_always,
        data_dir=tmp_path,
    )
    assert always_result["docked_pair_count"] >= 1
    assert always_result["dynamic_alert_count"] == 0
    assert always_result["sns_published"] is True
    assert len(fake_sns_always.messages) == 1
    subject = fake_sns_always.messages[0]["Subject"]
    assert "0 DYN ALERT" in subject
    assert "docked" in subject
