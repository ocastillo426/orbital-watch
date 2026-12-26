# orbital-watch Verification & Validation (V&V) Test Plan

## 1. Scope & Test Strategy

This test plan defines the verification and validation strategy for the `orbital-watch` conjunction screening pipeline across the Medallion storage layers (`bronze/` -> `silver/` -> `gold/`):

- **Unit Tests**: Validate isolated ingestion, schema validation, deduplication, epoch parsing, SGP4 initialization/propagation, and conjunction screening/reporting functions with deterministic inputs.
- **Fixture-Based Offline Data Quality (DQ) Tests**: Exercise ingestion and quarantine logic without live network calls to CelesTrak using static OMM JSON fixtures:
  - `tests/fixtures/valid_omm_sample.json` — three physically valid LEO CelesTrak OMM records (`ISS (ZARYA)` 25544, `CSS (TIANHE)` 48274, `HUBBLE SPACE TELESCOPE` 20580).
  - `tests/fixtures/malformed_omm_sample.json` — intentionally defective records covering missing required fields (`MEAN_MOTION`, `EPOCH`), `OBJECT_ID: null` (python-sgp4 analyst-object `TypeError` edge case), non-physical orbital elements (`ECCENTRICITY: 1.25`, `INCLINATION: 210.0`), stale epoch (`2020-01-01T00:00:00`), and duplicate `NORAD_CAT_ID` records (`90005`) with differing epochs.
- **Synthetic Known-Answer Orbital Math Verification**: Propagate constructed orbital states and co-orbital / intersecting synthetic pairs with analytically known separation, miss distance, and time of closest approach (TCA) to verify coordinate math and threshold classification independent of live ephemeris drift.
- **CI Evidence**: Automated `pytest` execution runs offline on every pull request targeting `main`, producing JUnit/console pass-fail evidence and verifying no regression in DQ quarantine behavior or orbital accuracy before merge.

### Out of Scope
- Live availability or rate-limiting behavior of external CelesTrak endpoints (tested separately via smoke/integration checks, not blocking offline PR gates).
- AWS deployment provisioning and IAM policies (verified during infrastructure validation).

---

## 2. Requirements Traceability Matrix

| Req ID | Requirement Summary | Acceptance Criteria | Verification Method | Target Test File |
| --- | --- | --- | --- | --- |
| `REQ-ING-01` | Ingest valid CelesTrak OMM JSON records into `bronze/` and preserve standard CCSDS fields. | All 3 records from `valid_omm_sample.json` parse cleanly with required CCSDS OMM fields intact and write valid JSONL/JSON output to `bronze/`. | Fixture-based offline DQ test | `tests/test_ingest.py` |
| `REQ-ING-02` | Quarantine records missing required fields (`MEAN_MOTION`, `EPOCH`, etc.). | Record `90001` in `malformed_omm_sample.json` is excluded from `silver/` and routed to quarantine with a descriptive rejection reason. | Fixture-based offline DQ test | `tests/test_ingest.py` |
| `REQ-ING-03` | Handle `OBJECT_ID: null` analyst objects without crashing `sgp4.omm.initialize`. | Record `90002` in `malformed_omm_sample.json` is either safely normalized (e.g., empty string / sentinel) before `sgp4.omm.initialize` or quarantined without raising an unhandled `TypeError`. | Fixture-based offline DQ test | `tests/test_ingest.py` |
| `REQ-ING-04` | Reject non-physical orbital elements and stale epochs. | Record `90003` (`ECCENTRICITY: 1.25`, `INCLINATION: 210.0`) and record `90004` (`EPOCH: 2020-01-01T00:00:00.000000`) are rejected from `silver/` and recorded in quarantine with reason codes for bounds and staleness. | Fixture-based offline DQ test | `tests/test_ingest.py` |
| `REQ-ING-05` | Deduplicate multiple records sharing the same `NORAD_CAT_ID`, keeping the latest `EPOCH`. | For `NORAD_CAT_ID: 90005` in `malformed_omm_sample.json`, `silver/` retains exactly one record with epoch `2026-12-20T14:00:00.000000` (`ELEMENT_SET_NO: 101`) and drops `2026-12-19T12:00:00.000000`. | Fixture-based offline DQ test | `tests/test_ingest.py` |
| `REQ-PROP-01` | Initialize `Satrec` objects cleanly from validated `silver/` OMM records. | Every record in `valid_omm_sample.json` initializes via `sgp4.omm.initialize` and propagates over the screening window with `error_code == 0`. | Unit & fixture test | `tests/test_propagate.py` |
| `REQ-PROP-02` | Propagate ECI state vectors accurately against known-answer cases. | Propagated position vectors match reference `sgp4` outputs within floating-point tolerance (`<= 1e-6 km` for identical epoch/elements) and return finite `r`, `v` vectors in kilometers and km/s. | Synthetic known-answer test | `tests/test_propagate.py` |
| `REQ-PROP-03` | Compute pairwise miss distance and TCA accurately for synthetic conjunctions. | A synthetic close-approach pair with known minimum separation is detected with miss distance error `<= 0.1 km` and TCA within one propagation step; well-separated pairs produce zero false alerts. | Synthetic known-answer test | `tests/test_propagate.py` |
| `REQ-PROP-04` | Isolate propagation errors on individual bad satellites without aborting the batch. | A satellite returning a non-zero SGP4 error code is logged/skipped while remaining valid satellites still produce propagated states and screening results. | Unit test | `tests/test_propagate.py` |
| `REQ-RPT-01` | Export `gold/` conjunction artifacts (JSON, text alert summary, CSV, and SQLite `pipeline_runs`/`conjunctions`) with deterministic schema and run-ID idempotency. | `export_gold_artifacts` and `format_alert_summary` write valid JSON, text summary, CSV (header-only when empty), and SQLite rows with `min_miss_distance_km` accuracy and no duplicates on repeated `run_id`. | Unit test | `tests/test_report.py` |
| `REQ-RPT-02` | Generate headless Matplotlib KPI summary PNG charts for populated and empty screening results. | `generate_kpi_chart` produces a valid PNG (`\x89PNG` magic header, size `> 1000` bytes) for both populated and empty event lists without requiring a display backend. | Unit test | `tests/test_report.py` |
| `REQ-RPT-03` | Persist pipeline parameters, numeric metrics (skipping `None`), and artifact files to local MLflow tracking storage. | `log_mlflow_run` writes params, non-null metrics, and artifact files under `tracking_dir` and returns a non-empty MLflow run ID offline. | Unit test | `tests/test_report.py` |
| `REQ-RPT-04` | Separate docked / co-moving pairs from dynamic conjunction events in Gold reports and gate Lambda SNS alerts via `SUPPRESS_DOCKED_ALERTS`. | `is_docked_pair` filters only low-distance, low-relative-speed pairs (not high-speed flybys); `format_alert_summary` separates dynamic vs. docked sections; `export_gold_artifacts` records `dynamic_alert_count` and `docked_pair_count` in its return dict and `alerts_<run_id>.json` (`counts`); `execute_lambda_run` suppresses SNS on docked-only runs when `suppress_docked_alerts=True` / `SUPPRESS_DOCKED_ALERTS=true` (unless `notify_always=True`) and formats subjects with `0 DYN ALERT` and `docked`. | Unit test | `tests/test_report.py`, `tests/test_lambda_handler.py` |

---

## 3. Pass / Fail Exit Criteria (Merge to `main`)

A pull request is eligible to merge into `main` only when **all** of the following pass:

### Pass Criteria
1. **Test Execution**: `pytest` exits with status `0` — **100% pass rate** across `tests/test_ingest.py`, `tests/test_propagate.py`, `tests/test_report.py`, and `tests/test_lambda_handler.py`, with no unexplained skips or `xfail` markers.
2. **Offline Determinism**: The entire PR test suite runs without network access using `tests/fixtures/valid_omm_sample.json` and `tests/fixtures/malformed_omm_sample.json`.
3. **Requirements Coverage**: Every requirement ID (`REQ-ING-01`..`REQ-ING-05`, `REQ-PROP-01`..`REQ-PROP-04`, `REQ-RPT-01`..`REQ-RPT-04`) is covered by at least one passing test.
4. **DQ Quarantine Integrity**: All intentionally defective records in `malformed_omm_sample.json` (`90001`–`90004`) are quarantined or safely handled as specified, and duplicate `90005` resolves strictly to the latest epoch.
5. **CI Evidence**: Green CI run attached to the PR with reproducible test logs; no changes outside task scope or unintended modifications to `tests/fixtures/` golden samples without review.

### Fail Criteria (Block Merge)
- Any failing test, unhandled `TypeError`/`ValueError`, or non-zero `pytest` exit code.
- Any valid record in `valid_omm_sample.json` failing `sgp4.omm.initialize` or producing non-zero SGP4 propagation error codes.
- Any malformed record (`90001`, `90003`, `90004`) leaking into `silver/` or duplicate `90005` resolving to the older epoch.
- Test flakiness caused by live external API calls or wall-clock-dependent assertions.
