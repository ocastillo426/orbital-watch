# orbital-watch

Automated satellite conjunction screening and alert pipeline built with **CelesTrak CCSDS OMM JSON**, **SGP4** orbital propagation, a **Medallion (`bronze/` → `silver/` → `gold/`)** data architecture, and serverless **AWS** orchestration.

> **Build Status:** Active 4-day sprint (Dec 20–23, 2026) — **Day 1 Complete** (`ingest.py`, `propagate.py`, offline V&V fixtures, and 10 passing `pytest` checks).

---

## Architecture Overview

```text
CelesTrak GP API (CCSDS OMM JSON)
        │
        ▼
[Bronze] Raw immutable snapshots (2-hr local TTL cache)
        │  src/ingest.py — schema, physics bounds, freshness, SGP4 smoke-init
        ▼
[Silver] Validated & deduplicated catalog + quarantine dead-letter JSON
        │  src/propagate.py — SGP4 TEME/ECI propagation + vectorized NumPy screening
        ▼
[Gold]   Conjunction alerts, SQLite/CSV analytics, KPI chart, MLflow logs (Day 2)
        │  src/lambda_handler.py — EventBridge -> Lambda -> S3 -> SNS (Day 3)
        ▼
Operational Alerts & Analytics
```

### Core Screening Math
Each validated satellite is propagated over a uniform UTC horizon grid using `sgp4`. Pairwise upper-triangle screening computes miss distance and relative speed at every timestep:

$$d_{ij}(t) = \Vert{}\mathbf{r}_i(t) - \mathbf{r}_j(t)\Vert{}_2, \qquad v_{\text{rel},ij}(t) = \Vert{}\mathbf{v}_i(t) - \mathbf{v}_j(t)\Vert{}_2$$

Pairs falling within configurable `WATCH` ($\le 100\text{ km}$) or `ALERT` ($\le 25\text{ km}$) thresholds are ranked by closest approach and reported with their Time of Closest Approach (TCA).

---

## Quick Start (Local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 1. Fetch & validate CelesTrak station orbits (Bronze -> Silver)
python -m src.ingest --group stations

# 2. Propagate 24-hour ephemerides & screen for conjunctions
python -m src.propagate --horizon-hours 24 --step-minutes 5

# 3. Run offline V&V test suite
python -m pytest -v
```

---

## Development Roadmap

- [x] **Day 1 — Core Ingestion & Propagation:** Repo scaffold, CelesTrak OMM Bronze→Silver pipeline with quarantine & deduplication (`src/ingest.py`), SGP4 + NumPy conjunction screening (`src/propagate.py`), offline fixtures, `docs/TEST_PLAN.md`, and `pytest` suites (10/10 passing).
- [ ] **Day 2 — Gold Layer & Containerization:** Alert formatting, Gold CSV/SQLite export, Matplotlib KPI chart, local `mlflow` run tracking (`src/report.py`), and `Dockerfile`.
- [ ] **Day 3 — AWS Deployment & CI:** Thin `src/lambda_handler.py` `.zip` package (`EventBridge` → `Lambda` → `S3` → `SNS`) and GitHub Actions CI with automated test evidence artifacts.
- [ ] **Day 4 — Analytics, Ops & Polish:** `sql/analytics.sql`, `docs/DATA_MAPPING.md`, `docs/RUNBOOK.md`, `k8s/cronjob.yaml`, and sample charts/alerts in `README.md`.
