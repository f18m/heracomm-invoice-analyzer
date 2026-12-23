-- Meter readings and usage history from Hera's portal, and the days they fill.
--
-- `hera portal sync` stores, for every supply contract it can match to a supply, the meter
-- readings the portal lists (the reading archive, the "turbobilling" readings) and its usage
-- history (one entry per billed period). They never change what a bill says: they only fill
-- the days no bill covers (see daily_usage.source).

-- What a meter's register showed on a day. value is the total of all bands; the bands are
-- in meter_reading_bands when the portal gives them. Gas meters count m3, taken as Smc.
CREATE TABLE meter_readings (
    id         INTEGER PRIMARY KEY,
    supply_id  INTEGER NOT NULL REFERENCES supplies (id) ON DELETE CASCADE,
    source     TEXT    NOT NULL CHECK (source IN ('archive', 'turbobilling')),
    meter_id   TEXT    NOT NULL,
    read_on    TEXT    NOT NULL,
    -- actual: read on the meter (by the distributor or the customer); estimated: not read
    kind       TEXT    NOT NULL CHECK (kind IN ('actual', 'estimated', 'unknown')),
    value      REAL    NOT NULL,
    first_seen TEXT    NOT NULL,
    last_seen  TEXT    NOT NULL,
    UNIQUE (supply_id, source, meter_id, read_on)
);

CREATE TABLE meter_reading_bands (
    reading_id INTEGER NOT NULL REFERENCES meter_readings (id) ON DELETE CASCADE,
    band       TEXT    NOT NULL,              -- F1, F2, F3; F0 for a single band
    value      REAL    NOT NULL,
    PRIMARY KEY (reading_id, band)
);

-- The portal's usage history: one entry per billed period, as the portal summarises its
-- bills. document_ref is the portal's id of the bill ('' when it gives none).
CREATE TABLE portal_usage (
    id           INTEGER PRIMARY KEY,
    supply_id    INTEGER NOT NULL REFERENCES supplies (id) ON DELETE CASCADE,
    document_ref TEXT    NOT NULL,
    period_start TEXT    NOT NULL,
    period_end   TEXT    NOT NULL,
    quantity     REAL    NOT NULL,
    kind         TEXT    NOT NULL CHECK (kind IN ('actual', 'estimated', 'unknown')),
    first_seen   TEXT    NOT NULL,
    last_seen    TEXT    NOT NULL,
    UNIQUE (supply_id, document_ref, period_start, period_end),
    CHECK (period_end >= period_start)
);

DROP VIEW v_daily_usage;
DROP VIEW v_weekly_usage;
DROP VIEW v_yearly_usage;

-- Derived data, rebuilt by every import, so it is recreated empty. A day of a supply comes
-- from its bills (one row per bill covering it, period_id set) or, when no bill covers it,
-- from the portal: its usage history first, else the difference between two actual meter
-- readings spread over the days between them (one row, period_id NULL, no cost).
DROP TABLE daily_usage;
CREATE TABLE daily_usage (
    period_id   INTEGER REFERENCES billing_periods (id) ON DELETE CASCADE,
    day         TEXT    NOT NULL,
    supply_id   INTEGER NOT NULL REFERENCES supplies (id) ON DELETE CASCADE,
    utility     TEXT    NOT NULL,
    quantity    REAL    NOT NULL,
    unit        TEXT    NOT NULL,
    cost_eur    REAL,                       -- share of total_eur; NULL for a day filled from the portal
    materia_eur REAL,                       -- share of the "materia" cost line
    source      TEXT    NOT NULL DEFAULT 'bill' CHECK (source IN ('bill', 'usage_history', 'meter_readings')),
    UNIQUE (period_id, day),
    CHECK ((source = 'bill') = (period_id IS NOT NULL))
);
CREATE INDEX daily_usage_supply_day ON daily_usage (supply_id, day);

-- Usage per supply and day: the sum over the bills covering the day, or the portal's
-- figure for a day no bill covers (filled_from says which source; NULL for a billed day).
CREATE VIEW v_daily_usage AS
SELECT u.supply_id,
       s.code AS supply_code,
       s.name AS supply_name,
       u.utility,
       u.day,
       u.unit,
       SUM(u.quantity)                                                  AS quantity,
       CASE WHEN COUNT(u.cost_eur) = COUNT(*) THEN SUM(u.cost_eur) END       AS cost_eur,
       CASE WHEN COUNT(u.materia_eur) = COUNT(*) THEN SUM(u.materia_eur) END AS materia_eur,
       COUNT(u.period_id)                                               AS periods,
       MAX(CASE WHEN u.source <> 'bill' THEN u.source END)              AS filled_from
FROM daily_usage u
JOIN v_supplies s ON s.supply_id = u.supply_id
GROUP BY u.supply_id, u.day;

-- Weekly totals per supply: 52 weeks of 7 days counted from 1 January, so week N covers
-- the same dates every year; week 52 also takes 31 December (and 30 December in leap years).
-- Weeks with no day are absent. Cost columns are NULL if any day lacks a cost (a day filled
-- from the portal has none). days_filled and quantity_filled: the days no bill covers that
-- the portal filled, and their usage (included in days_covered and quantity).
CREATE VIEW v_weekly_usage AS
SELECT u.supply_id,
       s.code AS supply_code,
       s.name AS supply_name,
       u.utility,
       u.year,
       u.week,
       date(printf('%04d-01-01', u.year), printf('+%d days', (u.week - 1) * 7)) AS week_start,
       CASE WHEN u.week = 52 THEN printf('%04d-12-31', u.year)
            ELSE date(printf('%04d-01-01', u.year), printf('+%d days', u.week * 7 - 1)) END AS week_end,
       u.unit,
       SUM(u.quantity)                                                  AS quantity,
       SUM(u.quantity) / COUNT(DISTINCT u.day)                          AS quantity_per_day,
       CASE WHEN COUNT(u.cost_eur) = COUNT(*) THEN SUM(u.cost_eur) END       AS cost_eur,
       CASE WHEN COUNT(u.materia_eur) = COUNT(*) THEN SUM(u.materia_eur) END AS materia_eur,
       COUNT(DISTINCT u.day)                                            AS days_covered,
       COUNT(DISTINCT u.period_id)                                      AS periods,
       COUNT(DISTINCT CASE WHEN u.source <> 'bill' THEN u.day END)     AS days_filled,
       TOTAL(CASE WHEN u.source <> 'bill' THEN u.quantity END)          AS quantity_filled
FROM (SELECT *,
             CAST(strftime('%Y', day) AS INTEGER) AS year,
             MIN((CAST(strftime('%j', day) AS INTEGER) - 1) / 7 + 1, 52) AS week
      FROM daily_usage) u
JOIN v_supplies s ON s.supply_id = u.supply_id
GROUP BY u.supply_id, u.year, u.week;

-- Yearly totals per supply, with coverage (share of the year's days with usage, billed or
-- filled from the portal). cost_eur is the cost of the billed days (NULL if one lacks it, or
-- the year has none); adjustments_eur the cost-only adjustments whose period ends in that
-- year; total_cost_eur both. days_filled and quantity_filled: as in v_weekly_usage.
CREATE VIEW v_yearly_usage AS
WITH usage AS (
    SELECT supply_id,
           utility,
           CAST(strftime('%Y', day) AS INTEGER) AS year,
           unit,
           SUM(quantity) AS quantity,
           CASE WHEN SUM(source = 'bill') > 0
                 AND COUNT(CASE WHEN source = 'bill' THEN cost_eur END) = SUM(source = 'bill')
                THEN TOTAL(CASE WHEN source = 'bill' THEN cost_eur END) END AS cost_eur,
           CASE WHEN SUM(source = 'bill') > 0
                 AND COUNT(CASE WHEN source = 'bill' THEN materia_eur END) = SUM(source = 'bill')
                THEN TOTAL(CASE WHEN source = 'bill' THEN materia_eur END) END AS materia_eur,
           COUNT(DISTINCT day) AS days_covered,
           100.0 * COUNT(DISTINCT day) / (julianday(strftime('%Y', day) || '-12-31')
                               - julianday(strftime('%Y', day) || '-01-01') + 1) AS coverage_pct,
           COUNT(DISTINCT CASE WHEN source <> 'bill' THEN day END) AS days_filled,
           TOTAL(CASE WHEN source <> 'bill' THEN quantity END)     AS quantity_filled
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
       u.coverage_pct,
       u.days_filled,
       u.quantity_filled
FROM usage u
JOIN v_supplies s ON s.supply_id = u.supply_id
LEFT JOIN adjustments a ON a.supply_id = u.supply_id AND a.year = u.year;
