-- =============================================================================
-- Orbital Watch — Gold Layer Analytical Queries (SQLite)
-- =============================================================================
-- Target database: data/gold/orbital_watch.db
-- Schema created by: src/report.py (export_gold_artifacts)
--
-- Tables:
--   pipeline_runs (
--     run_id, executed_at_utc, satellite_group, horizon_hours, step_minutes,
--     alert_km, watch_km, total_raw, valid_count, quarantined_count,
--     duplicates_removed, alert_count, watch_count, min_miss_distance_km
--   )
--   conjunctions (
--     id, run_id, primary_norad_id, primary_name, secondary_norad_id,
--     secondary_name, tca_utc, miss_distance_km, rel_speed_km_s, severity
--   )
--
-- Usage:
--   sqlite3 -header -column data/gold/orbital_watch.db < sql/analytics.sql
-- =============================================================================


-- -----------------------------------------------------------------------------
-- 1. Latest Run KPI Summary
--    Displays catalog validation/quarantine rates, deduplication count,
--    ALERT/WATCH totals, and the closest sampled miss distance.
-- -----------------------------------------------------------------------------
WITH latest_run AS (
    SELECT *
    FROM pipeline_runs
    ORDER BY executed_at_utc DESC, rowid DESC
    LIMIT 1
)
SELECT
    run_id,
    executed_at_utc,
    satellite_group,
    horizon_hours,
    step_minutes,
    total_raw,
    valid_count,
    ROUND(100.0 * valid_count / NULLIF(total_raw, 0), 2) AS valid_rate_pct,
    quarantined_count,
    ROUND(100.0 * quarantined_count / NULLIF(total_raw, 0), 2) AS quarantine_rate_pct,
    duplicates_removed,
    alert_count,
    watch_count,
    (alert_count + watch_count) AS total_events,
    ROUND(min_miss_distance_km, 3) AS min_miss_distance_km
FROM latest_run;


-- -----------------------------------------------------------------------------
-- 2. Top 10 Closest Conjunctions in the Latest Run
--    Ranked by miss_distance_km ascending (closest approach first).
-- -----------------------------------------------------------------------------
WITH latest_run AS (
    SELECT run_id
    FROM pipeline_runs
    ORDER BY executed_at_utc DESC, rowid DESC
    LIMIT 1
)
SELECT
    c.primary_norad_id,
    c.primary_name,
    c.secondary_norad_id,
    c.secondary_name,
    c.tca_utc,
    ROUND(c.miss_distance_km, 3) AS miss_distance_km,
    ROUND(c.rel_speed_km_s, 3) AS rel_speed_km_s,
    c.severity
FROM conjunctions AS c
INNER JOIN latest_run AS lr
    ON c.run_id = lr.run_id
ORDER BY c.miss_distance_km ASC, c.tca_utc ASC
LIMIT 10;


-- -----------------------------------------------------------------------------
-- 3. Non-Docked / Dynamic Close Approaches Only (Latest Run)
--    Filters out mated/docked station modules (miss_distance_km < 2.0 km AND
--    rel_speed_km_s < 0.01 km/s) so operators can focus on true relative-motion
--    flyby risks while absorbing ~0.4-0.5 km SGP4 drift over 24h.
-- -----------------------------------------------------------------------------
WITH latest_run AS (
    SELECT run_id
    FROM pipeline_runs
    ORDER BY executed_at_utc DESC, rowid DESC
    LIMIT 1
)
SELECT
    c.primary_norad_id,
    c.primary_name,
    c.secondary_norad_id,
    c.secondary_name,
    c.tca_utc,
    ROUND(c.miss_distance_km, 3) AS miss_distance_km,
    ROUND(c.rel_speed_km_s, 3) AS rel_speed_km_s,
    c.severity
FROM conjunctions AS c
INNER JOIN latest_run AS lr
    ON c.run_id = lr.run_id
WHERE NOT (c.miss_distance_km < 2.0 AND c.rel_speed_km_s < 0.01)
ORDER BY c.miss_distance_km ASC, c.tca_utc ASC;


-- -----------------------------------------------------------------------------
-- 4. Most Frequently Flagged Satellite Pairs Across Historical Runs
--    Identifies persistent close-approach pairs (including docked stacks and
--    recurring co-orbital neighbors) across all recorded runs.
-- -----------------------------------------------------------------------------
SELECT
    primary_norad_id,
    primary_name,
    secondary_norad_id,
    secondary_name,
    COUNT(*) AS appearance_count,
    ROUND(MIN(miss_distance_km), 3) AS min_miss_distance_km,
    ROUND(AVG(rel_speed_km_s), 3) AS avg_rel_speed_km_s,
    SUM(CASE WHEN severity = 'ALERT' THEN 1 ELSE 0 END) AS alert_appearances,
    SUM(CASE WHEN severity = 'WATCH' THEN 1 ELSE 0 END) AS watch_appearances
FROM conjunctions
GROUP BY
    primary_norad_id,
    primary_name,
    secondary_norad_id,
    secondary_name
ORDER BY
    appearance_count DESC,
    min_miss_distance_km ASC;


-- -----------------------------------------------------------------------------
-- 5. Data-Quality Health Trend per Run
--    Tracks quarantine percentage and deduplication counts over time to spot
--    upstream CelesTrak catalog drift or stale-epoch spikes.
-- -----------------------------------------------------------------------------
SELECT
    run_id,
    executed_at_utc,
    satellite_group,
    total_raw,
    valid_count,
    quarantined_count,
    ROUND(100.0 * quarantined_count / NULLIF(total_raw, 0), 2) AS quarantine_pct,
    duplicates_removed,
    ROUND(100.0 * duplicates_removed / NULLIF(total_raw, 0), 2) AS duplicate_pct
FROM pipeline_runs
ORDER BY executed_at_utc ASC, rowid ASC;


-- -----------------------------------------------------------------------------
-- 6. Severity Breakdown (ALERT vs. WATCH) by Satellite Group
--    Joins conjunctions with pipeline_runs to compare alert volumes and
--    closest observed approaches across CelesTrak catalog groups.
-- -----------------------------------------------------------------------------
SELECT
    pr.satellite_group,
    COUNT(DISTINCT pr.run_id) AS total_runs,
    COUNT(c.id) AS total_events,
    SUM(CASE WHEN c.severity = 'ALERT' THEN 1 ELSE 0 END) AS alert_count,
    SUM(CASE WHEN c.severity = 'WATCH' THEN 1 ELSE 0 END) AS watch_count,
    ROUND(MIN(c.miss_distance_km), 3) AS closest_miss_distance_km,
    ROUND(AVG(c.rel_speed_km_s), 3) AS avg_rel_speed_km_s
FROM pipeline_runs AS pr
LEFT JOIN conjunctions AS c
    ON pr.run_id = c.run_id
GROUP BY pr.satellite_group
ORDER BY alert_count DESC, watch_count DESC, pr.satellite_group ASC;
