-- Supplies, cost-only adjustments, gas, and overlapping bills added up.
-- A supply is one meter point: an electricity POD or a gas PDR, read from the bill.
-- Periods imported before this migration go to an unidentified supply per utility until
-- `hera reparse` reads their codes.
--
-- Overlapping bills of a supply are added up, not replaced: a bill charges the actual
-- consumption since the last reading plus an estimate up to its end date, minus what the
-- previous bill had estimated for the same days ("Ricalcolo consumi già fatturati in
-- acconto"). Its quantity and total are therefore net, and only the sum of all bills is
-- right. A day can get a negative share from a bill that mostly corrects an estimate.

CREATE TABLE supplies (
    id      INTEGER PRIMARY KEY,
    utility TEXT NOT NULL CHECK (utility IN ('electricity', 'gas', 'water')),
    code    TEXT,          -- POD or PDR; NULL for periods whose code could not be read
    label   TEXT,          -- name chosen by the user (`hera supplies label`)
    UNIQUE (utility, code)
);

ALTER TABLE billing_periods ADD COLUMN supply_id INTEGER REFERENCES supplies (id);
-- usage: consumption billed for the period; adjustment: a cost with no consumption
-- (e.g. "Altre partite" charged by a regulator's decision)
ALTER TABLE billing_periods ADD COLUMN kind TEXT NOT NULL DEFAULT 'usage' CHECK (kind IN ('usage', 'adjustment'));

INSERT INTO supplies (utility, code) SELECT DISTINCT utility, NULL FROM billing_periods;
UPDATE billing_periods
SET supply_id = (SELECT s.id FROM supplies s WHERE s.utility = billing_periods.utility AND s.code IS NULL);

DROP VIEW v_yearly_usage;
DROP VIEW v_weekly_usage;
DROP VIEW v_electricity_periods;
DROP VIEW v_periods;

-- Derived data, rebuilt by every import, so it is recreated empty: each counted period's
-- quantity and costs spread evenly over its days, one row per period and day.
DROP TABLE daily_usage;
CREATE TABLE daily_usage (
    period_id   INTEGER NOT NULL REFERENCES billing_periods (id) ON DELETE CASCADE,
    day         TEXT    NOT NULL,
    supply_id   INTEGER NOT NULL REFERENCES supplies (id) ON DELETE CASCADE,
    utility     TEXT    NOT NULL,
    quantity    REAL    NOT NULL,
    unit        TEXT    NOT NULL,
    cost_eur    REAL,                       -- share of total_eur
    materia_eur REAL,                       -- share of the "materia" cost line
    PRIMARY KEY (period_id, day)
);
CREATE INDEX daily_usage_supply_day ON daily_usage (supply_id, day);

-- Supplies with a display name (label, else code) and the dates their periods cover.
CREATE VIEW v_supplies AS
SELECT s.id AS supply_id,
       s.utility,
       s.code,
       s.label,
       COALESCE(s.label, s.code, 'unidentified ' || s.utility) AS name,
       MIN(p.period_start) AS first_day,
       MAX(p.period_end)   AS last_day,
       COUNT(p.id)         AS periods
FROM supplies s
LEFT JOIN billing_periods p ON p.supply_id = s.id AND p.run_id IN (SELECT id FROM v_current_runs)
GROUP BY s.id;

-- Periods from the current runs.
CREATE VIEW v_periods AS
SELECT p.id AS period_id,
       p.document_id,
       d.original_name,
       d.sha256,
       p.seq,
       p.utility,
       p.supply_id,
       s.code AS supply_code,
       COALESCE(s.label, s.code, 'unidentified ' || s.utility) AS supply_name,
       p.kind,
       p.layout,
       p.period_start,
       p.period_end,
       CAST(julianday(p.period_end) - julianday(p.period_start) + 1 AS INTEGER) AS days,
       p.issue_date,
       p.quantity,
       p.unit,
       p.total_eur,
       r.status AS run_status
FROM billing_periods p
JOIN v_current_runs r ON r.id = p.run_id
JOIN documents d ON d.id = p.document_id
LEFT JOIN supplies s ON s.id = p.supply_id;

-- The same bill imported twice from different files (same supply, dates, quantity and
-- total): only the first imported counts; the others are listed here.
CREATE VIEW v_duplicate_periods AS
SELECT *
FROM (SELECT p.period_id,
             (SELECT MIN(q.period_id) FROM v_periods q
               WHERE q.supply_id = p.supply_id AND q.kind = p.kind
                 AND q.period_start = p.period_start AND q.period_end = p.period_end
                 AND q.quantity IS p.quantity AND q.total_eur IS p.total_eur
                 AND q.period_id < p.period_id) AS duplicate_of
      FROM v_periods p)
WHERE duplicate_of IS NOT NULL;

-- Usage per supply and day: the sum over the bills covering the day.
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
       COUNT(*)                                                         AS periods
FROM daily_usage u
JOIN v_supplies s ON s.supply_id = u.supply_id
GROUP BY u.supply_id, u.day;

-- Electricity periods with their bands and cost lines as columns.
-- trasporto_e_oneri_eur is set on bills until 2022, which print transport and system
-- charges as one line; the two separate columns are then NULL.
CREATE VIEW v_electricity_periods AS
SELECT p.*,
       MAX(CASE WHEN v.name = 'f1_kwh' THEN v.value END)                    AS f1_kwh,
       MAX(CASE WHEN v.name = 'f23_kwh' THEN v.value END)                   AS f23_kwh,
       MAX(CASE WHEN v.name = 'materia_energia_eur' THEN v.value END)       AS materia_energia_eur,
       MAX(CASE WHEN v.name = 'trasporto_e_contatore_eur' THEN v.value END) AS trasporto_e_contatore_eur,
       MAX(CASE WHEN v.name = 'oneri_di_sistema_eur' THEN v.value END)      AS oneri_di_sistema_eur,
       MAX(CASE WHEN v.name = 'trasporto_e_oneri_eur' THEN v.value END)     AS trasporto_e_oneri_eur,
       MAX(CASE WHEN v.name = 'imposte_e_iva_eur' THEN v.value END)         AS imposte_e_iva_eur
FROM v_periods p
LEFT JOIN period_values v ON v.period_id = p.period_id
WHERE p.utility = 'electricity'
GROUP BY p.period_id;

-- Gas periods with their cost lines as columns (same conventions as electricity).
CREATE VIEW v_gas_periods AS
SELECT p.*,
       MAX(CASE WHEN v.name = 'materia_gas_eur' THEN v.value END)           AS materia_gas_eur,
       MAX(CASE WHEN v.name = 'trasporto_e_contatore_eur' THEN v.value END) AS trasporto_e_contatore_eur,
       MAX(CASE WHEN v.name = 'oneri_di_sistema_eur' THEN v.value END)      AS oneri_di_sistema_eur,
       MAX(CASE WHEN v.name = 'trasporto_e_oneri_eur' THEN v.value END)     AS trasporto_e_oneri_eur,
       MAX(CASE WHEN v.name = 'imposte_e_iva_eur' THEN v.value END)         AS imposte_e_iva_eur
FROM v_periods p
LEFT JOIN period_values v ON v.period_id = p.period_id
WHERE p.utility = 'gas'
GROUP BY p.period_id;

-- Weekly totals per supply: 52 weeks of 7 days counted from 1 January, so week N covers
-- the same dates every year; week 52 also takes 31 December (and 30 December in leap years).
-- Weeks with no billed day are absent. Cost columns are NULL if any day lacks a cost.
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
       COUNT(DISTINCT u.period_id)                                      AS periods
FROM (SELECT *,
             CAST(strftime('%Y', day) AS INTEGER) AS year,
             MIN((CAST(strftime('%j', day) AS INTEGER) - 1) / 7 + 1, 52) AS week
      FROM daily_usage) u
JOIN v_supplies s ON s.supply_id = u.supply_id
GROUP BY u.supply_id, u.year, u.week;

-- Yearly totals per supply, with coverage (share of the year's days that are billed).
-- cost_eur is the billed consumption; adjustments_eur the cost-only adjustments whose
-- period ends in that year; total_cost_eur both.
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
