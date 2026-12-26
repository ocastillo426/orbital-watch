# Operational Troubleshooting Runbook

This runbook provides **Symptom → Root Cause → Verification Command → Resolution** procedures for operating **orbital-watch** locally, in Docker, and on AWS.

> **Security Note:** All AWS examples use placeholders (`<ACCOUNT_ID>`, `<AWS_REGION>`, `<S3_BUCKET>`, `<SNS_TOPIC_ARN>`, `<LAMBDA_FUNCTION_NAME>`, `<ALERT_EMAIL>`). Never commit real account IDs, ARNs, or email addresses.

---

## Incident 1: CelesTrak HTTP 403 / Rate-Limiting or `"No GP data found"`

- **Symptom:** `src/ingest.py` raises `HTTPError: 403 Client Error` / `429 Too Many Requests`, times out, or raises `ValueError: No GP data found for CelesTrak group '...'`.
- **Root Cause:**
  1. Repeated manual runs with `--force-refresh` bypassed the 2-hour (`7200s`) Bronze cache TTL and triggered CelesTrak rate-limiting.
  2. The `group` argument does not match a valid CelesTrak `GROUP` query name (e.g., typo in `stations`, `active`, `starlink`).
  3. Upstream CelesTrak maintenance or User-Agent blocking.
- **Verification Command:**
  ```bash
  # Check cached Bronze snapshots and their modification times
  ls -lh --time-style=long-iso data/bronze/ 2>/dev/null || ls -lh data/bronze/

  # Test CelesTrak reachability using the pipeline's custom User-Agent
  curl -i -sS -A "orbital-watch/0.1 (github.com/ocastillo426/orbital-watch)" \
    "https://celestrak.org/NORAD/elements/gp.php?GROUP=stations&FORMAT=json" | head -n 20
  ```
- **Resolution:**
  1. **Avoid `--force-refresh`** during debugging; let `fetch_celestrak_gp` reuse the most recent Bronze snapshot within the 2-hour TTL.
  2. Confirm the `User-Agent` header in `src/ingest.py` remains descriptive (`orbital-watch/0.1 (github.com/ocastillo426/orbital-watch)`).
  3. Verify the requested `--group` matches a valid CelesTrak catalog name containing only `[A-Za-z0-9_-]+`.
  4. If rate-limited (`403`/`429`), pause scheduled triggers or back off at least 2 hours before retrying. For offline testing, run `python -m pytest -v`.

---

## Incident 2: Stale OMM Epochs / Spike in Silver Quarantine Counts

- **Symptom:** `quarantined_count` spikes unexpectedly in `pipeline_runs`, or `valid_count` drops sharply for a run.
- **Root Cause:**
  1. Upstream orbital elements exceed the **14-day freshness gate** (`DEFAULT_MAX_EPOCH_AGE_DAYS = 14`) or are more than 2 days in the future.
  2. **Analyst objects / debris edge case:** CelesTrak occasionally returns `"OBJECT_ID": null` for newly launched or uncatalogued analyst objects, which fails the required non-`None` check across all 17 CCSDS OMM fields.
  3. Malformed numeric values or SGP4 initialization errors (`sat.error != 0`).
- **Verification Command:**
  ```bash
  # Review quarantine trend across historical runs
  sqlite3 -header -column data/gold/orbital_watch.db \
    "SELECT run_id, executed_at_utc, total_raw, valid_count, quarantined_count,
            ROUND(100.0 * quarantined_count / NULLIF(total_raw, 0), 2) AS quarantine_pct
     FROM pipeline_runs ORDER BY executed_at_utc DESC LIMIT 10;"

  # Inspect rejection reasons in the latest Silver quarantine file
  LATEST_Q=$(ls -t data/silver/quarantine_*.json | head -n 1)
  python3 -c "import json, collections, sys; data = json.load(open('$LATEST_Q')); print('File:', '$LATEST_Q'); print('Total:', len(data)); print(collections.Counter(r for item in data for r in item['reasons']))"
  ```
- **Resolution:**
  1. If most reasons are `"OBJECT_ID is required and must not be None"`, verify the offending `NORAD_CAT_ID`s are known analyst objects (expected safe quarantine).
  2. If most reasons are `"EPOCH is older than 14 days"`, check whether CelesTrak is serving stale data or whether a cached Bronze file is outdated. Only adjust `--max-age-days` temporarily for historical replay, never silently in production.
  3. Confirm no schema changes occurred in CelesTrak's GP JSON response format by inspecting the raw Bronze file referenced by that run.

---

## Incident 3: Alert Fatigue from Docked Station Modules

- **Symptom:** High `ALERT` counts showing `miss_distance_km: 0.000` and `rel_speed_km_s: 0.000` (e.g., mated/docked ISS modules sharing identical orbital elements).
- **Root Cause:** In the `stations` group, visiting spacecraft and docked modules propagate with virtually identical state vectors (`d ≈ 0 km`, `v_rel ≈ 0 km/s`), so upper-triangle screening flags them as `ALERT <= 25.0 km`.
- **Verification Command:**
  ```bash
  # Compare total alerts vs. dynamic flyby approaches (rel_speed_km_s > 0.001 km/s)
  sqlite3 -header -column data/gold/orbital_watch.db "
    WITH latest AS (SELECT run_id FROM pipeline_runs ORDER BY executed_at_utc DESC LIMIT 1)
    SELECT c.primary_name, c.secondary_name,
           ROUND(c.miss_distance_km, 3) AS miss_km,
           ROUND(c.rel_speed_km_s, 3) AS rel_km_s, c.severity
    FROM conjunctions c JOIN latest l ON c.run_id = l.run_id
    WHERE c.rel_speed_km_s > 0.001
    ORDER BY c.miss_distance_km ASC LIMIT 10;
  "
  ```
- **Resolution:**
  1. **Use the v1.1.1 docked-pair report filter (`src.report.is_docked_pair`):** `format_alert_summary` separates dynamic close approaches from docked / co-moving pairs (`miss_distance_km < 5.0` and `rel_speed_km_s < 0.01`), which absorbs ~0.4–0.5 km SGP4 epoch/BSTAR drift between mated ISS/Tiangong modules over 24h while preserving high-speed flyby alerts. It prints `"No dynamic (non-docked) conjunction events within watch threshold."` when only docked pairs exist and reports filtered pairs under `"Docked / co-moving pairs filtered:"`.
  2. **Suppress docked-only SNS alerts in Lambda (`SUPPRESS_DOCKED_ALERTS`):** Set the `SUPPRESS_DOCKED_ALERTS=true` environment variable (or pass `"suppress_docked_alerts": true` in the Lambda event payload; default `False`) to suppress SNS publishing when `dynamic_alert_count == 0` and `notify_always` is `False`. SNS subjects report `"[orbital-watch] {group}: {dynamic_alert_count} DYN ALERT / {watch_count} WATCH ({docked_pair_count} docked)"`.
  3. **Review the daily EventBridge schedule:** The production daily schedule is `orbital-watch-daily` (`cron(0 14 * * ? *)`, timezone `America/Denver`). Confirm whether it is running with `SUPPRESS_DOCKED_ALERTS=true` if docked-only notifications are causing alert fatigue.
  4. Use query **(3) Non-Docked / Dynamic Close Approaches Only** in [analytics.sql](../sql/analytics.sql) for ad-hoc operational triage in SQLite rather than raising `alert_km` blindly.

---

## Incident 4: Docker Build or Runtime Issues

- **Symptom:** Docker build fails to connect to daemon, container fails with `PermissionError` writing to `/app/data`, Matplotlib fails with a display error (`TclError` / `$DISPLAY`), or CLI arguments are ignored.
- **Root Cause:**
  1. Docker daemon is not running locally.
  2. Host bind-mount directory permissions conflict with the container user.
  3. Matplotlib backend is not set to `Agg` in a headless container.
  4. `docker run` overrides `ENTRYPOINT` instead of appending arguments to `ENTRYPOINT ["python", "-m", "src.report"]`.
- **Verification Command:**
  ```bash
  docker info >/dev/null && echo "Docker daemon OK"
  docker inspect orbital-watch:local --format 'Entrypoint={{.Config.Entrypoint}} Cmd={{.Config.Cmd}} Env={{.Config.Env}}'
  ls -ld ./data
  ```
- **Resolution:**
  1. Start Docker Desktop / `dockerd` before building (`docker build -t orbital-watch:local .`).
  2. Ensure the bind-mounted host directory exists and is writable:
     ```bash
     mkdir -p data && docker run --rm -v "$(pwd)/data:/app/data" orbital-watch:local --group stations --no-mlflow
     ```
  3. Verify `MPLBACKEND=Agg` is set in both `Dockerfile` and Kubernetes/runtime env overrides.
  4. Pass CLI flags directly after the image name (do **not** pass `--entrypoint` unless intentionally replacing `python -m src.report`).

---

## Incident 5: AWS Lambda, S3, SNS, or EventBridge Failures

- **Symptom:** Scheduled runs fail silently, no new objects appear in `s3://<S3_BUCKET>/{bronze,silver,gold}/`, no SNS email arrives, or Lambda crashes with `ImportError` / `AccessDenied`.
- **Root Cause:**
  1. **Architecture wheel mismatch:** `scripts/build_lambda_zip.sh` built `x86_64` wheels for an `arm64` Lambda runtime (or vice versa), causing `ImportError` for `numpy`/`sgp4` C extensions.
  2. **Unconfirmed SNS subscription:** `<ALERT_EMAIL>` is still in `PendingConfirmation`.
  3. **IAM permission error:** Lambda execution role lacks `s3:PutObject` on `arn:aws:s3:::<S3_BUCKET>/*` or `sns:Publish` on `<SNS_TOPIC_ARN>`.
  4. **EventBridge schedule disabled** or pointing to an outdated target/payload.
- **Verification Command:**
  ```bash
  # Tail CloudWatch Logs (7-day retention)
  aws logs tail "/aws/lambda/<LAMBDA_FUNCTION_NAME>" \
    --region <AWS_REGION> --since 2h --follow

  # Check latest objects in S3 Medallion prefixes
  aws s3 ls "s3://<S3_BUCKET>/gold/" --region <AWS_REGION> | tail -n 10

  # Verify SNS subscription confirmation status (look for Confirmed vs PendingConfirmation)
  aws sns list-subscriptions-by-topic \
    --topic-arn "arn:aws:sns:<AWS_REGION>:<ACCOUNT_ID>:<SNS_TOPIC_NAME>" \
    --region <AWS_REGION>

  # Check EventBridge Scheduler state (daily schedule: cron(0 14 * * ? *), America/Denver)
  aws scheduler get-schedule --name orbital-watch-daily --region <AWS_REGION>
  ```
- **Resolution:**
  1. **Rebuild Lambda ZIP for the matching architecture** (default is `arm64` / `aarch64`):
     ```bash
     ./scripts/build_lambda_zip.sh arm64
     aws lambda update-function-code \
       --function-name <LAMBDA_FUNCTION_NAME> \
       --zip-file fileb://orbital_watch_lambda.zip \
       --region <AWS_REGION>
     ```
  2. **SNS email confirmation:** Ask the owner of `<ALERT_EMAIL>` to click the confirmation link in the AWS SNS email, or re-subscribe if expired.
  3. **IAM least-privilege check:** Confirm the execution role grants:
     - `s3:PutObject` on `arn:aws:s3:::<S3_BUCKET>/{bronze,silver,gold}/*`
     - `sns:Publish` on `arn:aws:sns:<AWS_REGION>:<ACCOUNT_ID>:<SNS_TOPIC_NAME>`
     - `logs:CreateLogGroup`, `logs:CreateLogStream`, `logs:PutLogEvents`
  4. **Pause / Resume EventBridge schedule `orbital-watch-12h`:**
     ```bash
     # Pause
     aws scheduler update-schedule --name orbital-watch-12h --region <AWS_REGION> \
       --state DISABLED \
       --schedule-expression "rate(12 hours)" \
       --flexible-time-window '{"Mode":"OFF"}' \
       --target '{"Arn":"arn:aws:lambda:<AWS_REGION>:<ACCOUNT_ID>:function:<LAMBDA_FUNCTION_NAME>","RoleArn":"arn:aws:iam::<ACCOUNT_ID>:role/<SCHEDULER_ROLE_NAME>"}'

     # Resume
     aws scheduler update-schedule --name orbital-watch-12h --region <AWS_REGION> \
       --state ENABLED \
       --schedule-expression "rate(12 hours)" \
       --flexible-time-window '{"Mode":"OFF"}' \
       --target '{"Arn":"arn:aws:lambda:<AWS_REGION>:<ACCOUNT_ID>:function:<LAMBDA_FUNCTION_NAME>","RoleArn":"arn:aws:iam::<ACCOUNT_ID>:role/<SCHEDULER_ROLE_NAME>"}'
     ```

---

## Quick Checklists

### Pre-Deployment Checklist
- [ ] `python -m pytest -v` passes offline with no errors.
- [ ] `scripts/build_lambda_zip.sh arm64` matches the Lambda function architecture.
- [ ] S3 bucket `<S3_BUCKET>` has a **30-day** lifecycle expiration rule on `bronze/`, `silver/`, and `gold/`.
- [ ] CloudWatch Log Group `/aws/lambda/<LAMBDA_FUNCTION_NAME>` retention is set to **7 days**.
- [ ] SNS email subscription for `<ALERT_EMAIL>` shows `Confirmed` (not `PendingConfirmation`).
- [ ] `orbital-watch-12h` EventBridge schedule is `ENABLED` with valid IAM target role.
- [ ] No secrets, real account IDs, ARNs, or emails are committed to the repository.

### Post-Incident Checklist
- [ ] Root cause documented with exact `run_id`, CloudWatch request ID, or container log excerpt.
- [ ] Affected `quarantine_<run_id>.json` and `alerts_<run_id>.json` artifacts reviewed.
- [ ] One clean verification run executed without `--force-refresh` (unless stale cache was the cause).
- [ ] Monitoring/schedule (`orbital-watch-12h` or Kubernetes `CronJob`) restored to normal cadence.
- [ ] Follow-up action items filed if code, threshold, or IAM policy changes are needed.
