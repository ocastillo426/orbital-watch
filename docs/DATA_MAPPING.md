# Data Mapping Specification

This document defines the source-to-target schema, validation rules, deduplication behavior, SGP4 transformations, and storage lifecycle for **orbital-watch**.

---

## 1. End-to-End Medallion Flow

```mermaid
flowchart LR
    A["CelesTrak GP API<br/>(CCSDS OMM JSON)"] --> B["Bronze Layer<br/>&lt;group&gt;_&lt;timestamp&gt;.json<br/>(Immutable raw snapshot, 2h cache TTL)"]
    B -->|"src/ingest.py<br/>validate_omm_record<br/>promote_bronze_to_silver"| C["Silver Layer<br/>catalog_&lt;run_id&gt;.json<br/>quarantine_&lt;run_id&gt;.json"]
    C -->|"src/propagate.py<br/>SGP4 TEME propagation<br/>Upper-triangle screening"| D["Gold Layer<br/>alerts_&lt;run_id&gt;.json<br/>alert_summary_&lt;run_id&gt;.txt<br/>conjunctions_&lt;run_id&gt;.csv<br/>kpi_&lt;run_id&gt;.png<br/>orbital_watch.db"]
    D -->|"src/lambda_handler.py<br/>(optional AWS delivery)"| E["S3 &amp; SNS Alerts"]
```

- **Source:** `https://celestrak.org/NORAD/elements/gp.php?GROUP=<group>&FORMAT=json`
- **Bronze:** Raw response text persisted verbatim via exclusive file creation (`"x"` mode) so snapshots within the same second do not overwrite one another. Local cache TTL is `7200` seconds (2 hours).
- **Silver:** Normalized, deduplicated, SGP4-initializable OMM records plus a dead-letter quarantine file containing rejected records and reasons.
- **Gold:** Screened conjunction events, alert summaries, KPI charts, and idempotent SQLite tables keyed by `run_id`.

---

## 2. Source-to-Silver Field Mapping (17 Required CCSDS OMM Fields)

All 17 fields listed in `REQUIRED_OMM_FIELDS` (`src/ingest.py`) must be present and non-`null`. Validation collects **all** errors for a record before running the SGP4 smoke-initialization check (`sgp4.omm.initialize`).

| # | CCSDS OMM Field | Source Type | Units | Validation / Physics Rule | Normalization | Quarantine Behavior |
| :- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | `OBJECT_NAME` | `string` | — | Required, non-`None`, non-empty after `.strip()`. | Trimmed string. | Quarantined if missing, `null`, non-string, or blank. |
| 2 | `OBJECT_ID` | `string` | — | Required, non-`None`, non-empty after `.strip()` (COSPAR international designator, e.g., `1998-067A`). | Trimmed string. | Quarantined if missing, `null` (common for analyst objects), non-string, or blank. |
| 3 | `EPOCH` | `string` | UTC (ISO-8601) | Required, non-`None`, valid ISO-8601 datetime string. Freshness gate: `age_days <= 14` (default `DEFAULT_MAX_EPOCH_AGE_DAYS`) and `age_days >= -2` (not more than 2 days in the future). | Converted to UTC, then stored as naive ISO-8601 with microsecond precision (`timespec="microseconds"`). | Quarantined if unparseable, non-string, stale (> 14 days old), or > 2 days in the future. |
| 4 | `MEAN_MOTION` | `number` | rev/day | Required, non-`None`, finite float (not `bool`), `MEAN_MOTION > 0`. | Cast to Python `float`. | Quarantined if missing, `null`, `bool`, non-finite (`NaN`/`Inf`), non-numeric, or `<= 0`. |
| 5 | `ECCENTRICITY` | `number` | dimensionless | Required, non-`None`, finite float (not `bool`), `0 <= ECCENTRICITY < 1` (bound elliptical orbit). | Cast to Python `float`. | Quarantined if missing, `null`, `bool`, non-finite, or outside `[0, 1)`. |
| 6 | `INCLINATION` | `number` | degrees | Required, non-`None`, finite float (not `bool`), `0 <= INCLINATION <= 180`. | Cast to Python `float`. | Quarantined if missing, `null`, `bool`, non-finite, or outside `[0, 180]`. |
| 7 | `RA_OF_ASC_NODE` | `number` | degrees | Required, non-`None`, finite float (not `bool`), `0 <= RA_OF_ASC_NODE <= 360`. | Cast to Python `float`. | Quarantined if missing, `null`, `bool`, non-finite, or outside `[0, 360]`. |
| 8 | `ARG_OF_PERICENTER` | `number` | degrees | Required, non-`None`, finite float (not `bool`), `0 <= ARG_OF_PERICENTER <= 360`. | Cast to Python `float`. | Quarantined if missing, `null`, `bool`, non-finite, or outside `[0, 360]`. |
| 9 | `MEAN_ANOMALY` | `number` | degrees | Required, non-`None`, finite float (not `bool`), `0 <= MEAN_ANOMALY <= 360`. | Cast to Python `float`. | Quarantined if missing, `null`, `bool`, non-finite, or outside `[0, 360]`. |
| 10 | `EPHEMERIS_TYPE` | `integer` | code | Required, non-`None` (typically `0` for SGP4/SDP4). Validated by `sgp4.omm.initialize`. | Preserved as-is. | Quarantined if missing, `null`, or rejected during SGP4 init. |
| 11 | `CLASSIFICATION_TYPE` | `string` | code | Required, non-`None` (typically `"U"` for unclassified). Validated by `sgp4.omm.initialize`. | Preserved as-is. | Quarantined if missing, `null`, or rejected during SGP4 init. |
| 12 | `NORAD_CAT_ID` | `integer` or numeric `string` | — | Required, non-`None`, positive integer (`> 0`), not a `bool`. Digit-only strings (e.g., `"25544"`) are accepted and parsed. | Cast to Python `int`. | Quarantined if missing, `null`, `bool`, non-numeric, or `<= 0`. |
| 13 | `ELEMENT_SET_NO` | `integer` | — | Required, non-`None`. Validated by `sgp4.omm.initialize`. | Preserved as-is. | Quarantined if missing, `null`, or rejected during SGP4 init. |
| 14 | `REV_AT_EPOCH` | `integer` | revolutions | Required, non-`None`. Validated by `sgp4.omm.initialize`. | Preserved as-is. | Quarantined if missing, `null`, or rejected during SGP4 init. |
| 15 | `BSTAR` | `number` | 1 / Earth radius | Required, non-`None`, finite float (not `bool`). | Cast to Python `float`. | Quarantined if missing, `null`, `bool`, non-finite, or non-numeric. |
| 16 | `MEAN_MOTION_DOT` | `number` | rev/day² | Required, non-`None`, finite float (not `bool`). | Cast to Python `float`. | Quarantined if missing, `null`, `bool`, non-finite, or non-numeric. |
| 17 | `MEAN_MOTION_DDOT` | `number` | rev/day³ | Required, non-`None`, finite float (not `bool`). | Cast to Python `float`. | Quarantined if missing, `null`, `bool`, non-finite, or non-numeric. |

> **Additional SGP4 Gate:** If all 17 field checks pass, `validate_omm_record` invokes `omm.initialize(sat, normalized)`. Any exception or non-zero `sat.error` quarantines the record with `"SGP4 initialization failed..."`.

---

## 3. Deduplication & Quarantine Schema

### Deduplication Key & Tie-Breaking (`catalog_<run_id>.json`)
- **Primary key:** `NORAD_CAT_ID` (`int`).
- **Rule:** When duplicate `NORAD_CAT_ID` entries pass validation within the same run, `promote_bronze_to_silver` increments `duplicates_removed` and retains the record with the **newest `EPOCH`**. Equal epochs retain the earlier record.
- **File format:** JSON array of normalized OMM dictionaries.

### Quarantine Dead-Letter File (`quarantine_<run_id>.json`)
- **File format:** JSON array of objects, one per rejected raw record:

```json
[
  {
    "record": {
      "OBJECT_NAME": "EXAMPLE-SAT",
      "NORAD_CAT_ID": 99999,
      "EPOCH": "2020-01-01T00:00:00"
    },
    "reasons": [
      "OBJECT_ID is required and must not be None",
      "EPOCH is older than 14 days"
    ]
  }
]
```

### Run ID Format
`run_id` is generated as `<YYYYMMDDTHHMMSSZ>_<uuid4_hex>` (UTC timestamp + 32-char hex UUID) to guarantee uniqueness across concurrent or rapid sequential runs.

---

## 4. Silver-to-Gold Transformation Mapping

`src/propagate.py` initializes `Satrec` objects from Silver records, propagates states in the **TEME/ECI** frame on a uniform UTC time grid (`horizon_hours`, `step_minutes`), and screens every unique satellite pair `(i, j)` with `i < j`.

### Intermediate Ephemeris Arrays (`propagate_ephemeris`)
| Field | Shape / Type | Units / Frame | Notes |
| :--- | :--- | :--- | :--- |
| `timestamps_utc` | `list[datetime]` length `T` | UTC | Uniform grid from `start_utc` through `horizon_hours`, including aligned endpoints. |
| `norad_ids` | `int64[N]` | — | Aligned with Silver catalog order. |
| `names` | `list[str]` length `N` | — | `OBJECT_NAME` per satellite. |
| `positions_km` | `float64[T, N, 3]` | km (TEME/ECI) | `NaN` when SGP4 returns a non-zero error code or non-finite state. |
| `velocities_km_s` | `float64[T, N, 3]` | km/s (TEME/ECI) | Masked alongside position on propagation error. |

### Pairwise Screening Formulas (`screen_conjunctions`)
- **Miss distance:** $d_{ij}(t) = \lVert \mathbf{r}_i(t) - \mathbf{r}_j(t) \rVert_2$ (km)
- **Relative speed:** $v_{\text{rel},ij}(t) = \lVert \mathbf{v}_i(t) - \mathbf{v}_j(t) \rVert_2$ (km/s)
- **TCA:** Grid timestamp `timestamps_utc[t*]` minimizing valid finite distance (no sub-step interpolation; ties pick the earliest timestamp).
- **Severity:** `ALERT` if $d_{\min} \le \text{alert\_km}$ (default `25.0 km`); `WATCH` if $\text{alert\_km} < d_{\min} \le \text{watch\_km}$ (default `100.0 km`). Pairs with $d_{\min} > \text{watch\_km}$ are omitted.

### Gold Output Mapping
| Source Field | `alerts_<run_id>.json` | `conjunctions_<run_id>.csv` | SQLite `conjunctions` | SQLite `pipeline_runs` |
| :--- | :--- | :--- | :--- | :--- |
| `run_id` | `run_id` | `run_id` | `run_id` (FK) | `run_id` (PK) |
| `executed_at_utc` | `generated_at_utc` | — | — | `executed_at_utc` (`TEXT`) |
| `group` | `group` | — | — | `satellite_group` (`TEXT`) |
| Screening config | `thresholds.{alert_km,watch_km}` | — | — | `horizon_hours`, `step_minutes`, `alert_km`, `watch_km` |
| Ingest summary | — | — | — | `total_raw`, `valid_count`, `quarantined_count`, `duplicates_removed` |
| Event aggregates | `counts.{alert_count,watch_count,total_events}` | — | — | `alert_count`, `watch_count`, `min_miss_distance_km` |
| `primary_norad_id` | `events[].primary_norad_id` | `primary_norad_id` | `primary_norad_id` (`INTEGER`) | — |
| `primary_name` | `events[].primary_name` | `primary_name` | `primary_name` (`TEXT`) | — |
| `secondary_norad_id` | `events[].secondary_norad_id` | `secondary_norad_id` | `secondary_norad_id` (`INTEGER`) | — |
| `secondary_name` | `events[].secondary_name` | `secondary_name` | `secondary_name` (`TEXT`) | — |
| `tca_utc` | `events[].tca_utc` (ISO-8601 UTC) | `tca_utc` | `tca_utc` (`TEXT`) | — |
| `miss_distance_km` | `events[].miss_distance_km` | `miss_distance_km` | `miss_distance_km` (`REAL`) | — |
| `rel_speed_km_s` | `events[].rel_speed_km_s` | `rel_speed_km_s` | `rel_speed_km_s` (`REAL`) | — |
| `severity` | `events[].severity` | `severity` | `severity` (`TEXT`: `ALERT`/`WATCH`) | — |

SQLite writes are **idempotent** per `run_id`: existing rows in `conjunctions` for `run_id` are deleted and replaced inside a single transaction, and `pipeline_runs` uses `INSERT OR REPLACE`.

Additional Gold artifacts:
- `alert_summary_<run_id>.txt`: Human-readable plain-text summary of the 10 closest events (also used as the SNS message body).
- `kpi_<run_id>.png`: Local headless Matplotlib PNG chart (catalog quality bar chart + closest conjunctions horizontal bar chart).

---

## 5. Storage & Retention Mapping

| Layer | Local Path (`src/report.py`) | AWS S3 Key (`src/lambda_handler.py`) | Artifacts | Retention Policy |
| :--- | :--- | :--- | :--- | :--- |
| **Bronze** | `data/bronze/` | `s3://<S3_BUCKET>/bronze/` | `<group>_<YYYYMMDDTHHMMSSZ>.json` | Local: 2-hour cache TTL (`DEFAULT_CACHE_TTL_SECONDS = 7200`). S3: **30-day** lifecycle expiration. |
| **Silver** | `data/silver/` | `s3://<S3_BUCKET>/silver/` | `catalog_<run_id>.json`, `quarantine_<run_id>.json` | S3: **30-day** lifecycle expiration. |
| **Gold** | `data/gold/` | `s3://<S3_BUCKET>/gold/` | `alerts_<run_id>.json`, `alert_summary_<run_id>.txt`, `conjunctions_<run_id>.csv` (local also includes `orbital_watch.db` and `kpi_<run_id>.png`) | S3: **30-day** lifecycle expiration. Local SQLite/MLflow (`mlruns/`): retained until manually pruned. |

> **Note:** In AWS Lambda (`src/lambda_handler.py`), working files are written under `/tmp/orbital-watch-data` and uploaded to S3 without `orbital_watch.db` or `kpi_<run_id>.png` (since `matplotlib` and `mlflow` are excluded from `requirements-lambda.txt`).
