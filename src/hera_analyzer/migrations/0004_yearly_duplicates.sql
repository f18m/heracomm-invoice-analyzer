-- Same as before, but a bill imported twice (from two different files, or a file and the
-- portal's copy) adds its adjustment euros once, as it already did for its usage.
DROP VIEW v_yearly_usage;
CREATE VIEW v_yearly_usage AS
WITH usage AS (
    SELECT supply_id,
           utility,
           CAST(strftime('%Y', day) AS INTEGER) AS year,
           unit,
           SUM(quantity)                                                AS quantity,
           CASE WHEN COUNT(cost_eur) = COUNT(*) THEN SUM(cost_eur) END       AS cost_eur,
           CASE WHEN COUNT(materia_eur) = COUNT(*) THEN SUM(materia_eur) END AS materia_eur,
           COUNT(DISTINCT day) AS days_covered,
           100.0 * COUNT(DISTINCT day) / (julianday(strftime('%Y', day) || '-12-31')
                               - julianday(strftime('%Y', day) || '-01-01') + 1) AS coverage_pct
    FROM daily_usage
    GROUP BY supply_id, year
),
adjustments AS (
    SELECT supply_id, CAST(strftime('%Y', period_end) AS INTEGER) AS year, SUM(total_eur) AS adjustments_eur
    FROM v_periods
    WHERE kind = 'adjustment' AND total_eur IS NOT NULL
      AND period_id NOT IN (SELECT period_id FROM v_cancelled_periods)
      AND period_id NOT IN (SELECT period_id FROM v_duplicate_periods)
    GROUP BY supply_id, year
)
SELECT u.supply_id,
       s.code AS supply_code,
       s.name AS supply_name,
       u.utility,
       u.year,
       u.unit,
       u.quantity,
       u.cost_eur,
       u.materia_eur,
       COALESCE(a.adjustments_eur, 0)          AS adjustments_eur,
       u.cost_eur + COALESCE(a.adjustments_eur, 0) AS total_cost_eur,
       u.days_covered,
       u.coverage_pct
FROM usage u
JOIN v_supplies s ON s.supply_id = u.supply_id
LEFT JOIN adjustments a ON a.supply_id = u.supply_id AND a.year = u.year;
