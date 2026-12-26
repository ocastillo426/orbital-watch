# orbital-watch

[![CI - V&V Test Suite](https://github.com/ocastillo426/orbital-watch/actions/workflows/ci.yml/badge.svg)](https://github.com/ocastillo426/orbital-watch/actions/workflows/ci.yml)

Automated satellite conjunction screening and alert pipeline powered by **CelesTrak CCSDS OMM JSON**, **SGP4** orbital propagation, a **Medallion (`bronze/` → `silver/` → `gold/`)** data architecture, and serverless **AWS** orchestration (`EventBridge` → `Lambda` → `S3` → `SNS`).

---

## Architecture

```text
CelesTrak GP API (CCSDS OMM JSON)
        │
        ▼
┌──────────────────────────────────────────────────────────────────────┐
│ [Bronze] Raw Immutable Snapshots (2-hr local TTL cache / S3 bronze/) │
└───────────────────────────────┬──────────────────────────────────────┘
                                │  src/ingest.py
                                │  • Schema, physics bounds & 14-day freshness checks
                                │  • SGP4 smoke-init gate + NORAD_CAT_ID dedup
                                ▼
┌──────────────────────────────────────────────────────────────────────┐
│ [Silver] Validated Catalog + Quarantine Dead-Letter JSON (silver/)   │
└───────────────────────────────┬──────────────────────────────────────┘
                                │  src/propagate.py
                                │  • SGP4 TEME/ECI propagation over uniform UTC grid
                                │  • Vectorized NumPy upper-triangle screening
                                ▼
┌──────────────────────────────────────────────────────────────────────┐
│ [Gold] Operational Outputs & Analytics (gold/)                       │
│  • AWS Serverless: JSON/TXT/CSV to S3 + SNS email alerts (Lambda)    │
│  • Local / Docker: SQLite DB, Matplotlib KPI chart, MLflow tracking  │
└──────────────────────────────────────────────────────────────────────┘
```

### Key Engineering Decisions
* **CCSDS OMM JSON over Legacy TLEs:** Live CelesTrak station catalogs already include 6-digit NORAD catalog numbers (e.g., `100057`, `100882`, `101527`) that exceed legacy 5-digit TLE limits. Ingesting structured OMM JSON directly into `sgp4.omm.initialize()` eliminates fixed-width parsing bugs and supports modern 9-digit IDs.
* **Quarantine Dead-Letter Pattern:** Invalid records (missing fields, `OBJECT_ID: null` analyst objects, non-elliptical eccentricity $e \ge 1$, or stale epochs $> 14$ days) are never silently dropped or allowed to crash propagation—they are routed to `quarantine_<run_id>.json` with explicit rejection reasons.
* **Lean Cloud Runtime (`arm64` `.zip`):** `src/report.py` lazy-imports `matplotlib` and `mlflow`, allowing `src/lambda_handler.py` to reuse the exact same core modules inside a ~21 MB Python 3.13 `arm64` Lambda `.zip` (`requests`, `sgp4`, `numpy` only—avoiding ECR container storage costs).

---

## Core Screening Math

Every validated Silver satellite is propagated to an identical UTC grid over a configurable horizon (default: 24 hours at 5-minute steps) using `sgp4`, producing TEME-frame position vectors $\mathbf{r}_i(t)$ (km) and velocity vectors $\mathbf{v}_i(t)$ (km/s). Upper-triangle pairwise screening ($i < j$) evaluates:

$$d_{ij}(t) = \Vert{}\mathbf{r}_i(t) - \mathbf{r}_j(t)\Vert{}_2, \qquad v_{\text{rel},ij}(t) = \Vert{}\mathbf{v}_i(t) - \mathbf{v}_j(t)\Vert{}_2$$

Pairs whose minimum miss distance falls within the `WATCH` ($\le 100\text{ km}$) or `ALERT` ($\le 25\text{ km}$) threshold are ranked ascending by closest approach and emitted with their Time of Closest Approach (TCA). Errored propagation steps are masked with `NaN` so a single bad state never corrupts unrelated pairs.

---

## Sample Outputs

### Auto-Generated Gold KPI Chart
![Orbital Watch KPI Summary Chart](docs/assets/sample_kpi_chart.png)

### Sample SNS Email Alert (Sanitized Live Run)
```text
Subject: [orbital-watch] stations: 0 DYN ALERT / 0 WATCH (46 docked)

=== ORBITAL-WATCH CONJUNCTION REPORT ===
Run ID:      20261224T051620Z_21e472ee67174771adc4f454e6547f84
Group:       stations
Horizon:     24.0 hours
Thresholds:  ALERT <= 25.0 km | WATCH <= 100.0 km
ALERT count: 46 (Dynamic: 0 | Docked: 46)
WATCH count: 0

No dynamic (non-docked) conjunction events within watch threshold.

Docked / Co-Moving Pairs Filtered (46):
- ISS (ZARYA) (NORAD 25544) / POISK (NORAD 36086) | miss: 0.000 km | rel: 0.000 km/s
- ISS (ZARYA) (NORAD 25544) / ISS (NAUKA) (NORAD 49044) | miss: 0.000 km | rel: 0.000 km/s
- ISS (ZARYA) (NORAD 25544) / PROGRESS-MS 34 (NORAD 68837) | miss: 0.000 km | rel: 0.000 km/s
... (43 more docked/co-moving pairs omitted)
```

> **Operational Observation:** In the `stations` group, docked vehicles and modules (ISS stack and Tiangong/CSS stack) share nearly identical orbital elements (exhibiting ~0.4–0.5 km SGP4 drift over 24h). The v1.1.1 docked-pair filter classifies pairs with `miss_distance < 5.0 km` and `rel_speed < 0.01 km/s` as docked/co-moving—mirrored in Query 3 of [`sql/analytics.sql`](sql/analytics.sql)—while keeping all high-speed close flybys in the dynamic section. On AWS Lambda, set `SUPPRESS_DOCKED_ALERTS=true` (or pass `"suppress_docked_alerts": true` in the event payload) to suppress SNS emails when only docked pairs are detected.

---

## Quick Start

### 1. Local Python Pipeline
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# End-to-end Bronze -> Silver -> Gold + KPI chart + MLflow run
python -m src.report --group stations

# Run analytical SQL queries over the Gold SQLite database
sqlite3 -header -column data/gold/orbital_watch.db < sql/analytics.sql

# Run full offline V&V test suite (24 offline tests, zero network/AWS calls)
python -m pytest -v
```

### 2. Docker Execution
```bash
docker build -t orbital-watch:local .
docker run --rm -v "$(pwd)/data:/app/data" orbital-watch:local --group stations --no-mlflow
```

### 3. AWS Serverless Packaging & Deployment
Build the Linux Python 3.13 `arm64` Lambda package (zero Docker/ECR registry required):
```bash
./scripts/build_lambda_zip.sh arm64
```
Production deployment uses least-privilege IAM roles (`s3:PutObject` scoped to a single bucket with 30-day lifecycle expiration, `sns:Publish` scoped to one topic), **7-day CloudWatch Log retention**, and an **EventBridge Scheduler** daily trigger (`cron(0 14 * * ? *)`, `America/Denver`). For container-orchestrated environments, [`k8s/cronjob.yaml`](k8s/cronjob.yaml) provides an equivalent Kubernetes `batch/v1` `CronJob`.

---

## Documentation & Verification Artifacts

| Artifact | Purpose |
| :--- | :--- |
| [`docs/TEST_PLAN.md`](docs/TEST_PLAN.md) | Requirements traceability matrix (`REQ-ING`, `REQ-PROP`, `REQ-RPT`), test strategy, and merge exit criteria |
| [`docs/DATA_MAPPING.md`](docs/DATA_MAPPING.md) | Source-to-target schema, physics bounds, and Medallion lineage (`CelesTrak OMM` → `Bronze` → `Silver` → `Gold`) |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | Operational troubleshooting SOPs for rate limits, stale epochs, Docker, and AWS Lambda/SNS/EventBridge |
| [`sql/analytics.sql`](sql/analytics.sql) | Reusable SQLite KPI, non-docked encounter, repeat-pair, and DQ trend queries |
| [`k8s/cronjob.yaml`](k8s/cronjob.yaml) | Kubernetes `CronJob` manifest mirroring the scheduled cloud screening workload |
| [`.github/workflows/ci.yml`](.github/workflows/ci.yml) | Runs `pytest` on every push/PR and publishes JUnit + Markdown V&V test evidence artifacts |
