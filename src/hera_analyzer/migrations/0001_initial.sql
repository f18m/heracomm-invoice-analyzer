-- Initial schema.
-- Dates are ISO-8601 text (YYYY-MM-DD), timestamps ISO-8601 UTC text.
-- Tables are written by the `hera` command; the v_* views are the read interface
-- for Grafana and other tools, so change them with care.

-- One row per imported PDF. The file itself is in the archive under archive_path
-- (relative to the data folder), named after its SHA-256.
CREATE TABLE documents (
    id            INTEGER PRIMARY KEY,
    sha256        TEXT    NOT NULL UNIQUE,
    archive_path  TEXT    NOT NULL,
    original_name TEXT    NOT NULL,
    size_bytes    INTEGER NOT NULL,
    source        TEXT    NOT NULL DEFAULT 'folder' CHECK (source IN ('folder', 'portal', 'email')),
    imported_at   TEXT    NOT NULL
);

-- Every time a parser reads a document. A document's latest run per parser is the one in use;
-- older runs are kept so a parser upgrade can be compared with what it replaced.
CREATE TABLE extraction_runs (
    id             INTEGER PRIMARY KEY,
    document_id    INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    parser         TEXT    NOT NULL,
    parser_version INTEGER NOT NULL,
    ran_at         TEXT    NOT NULL,
    -- ok: periods found, all values found; partial: periods found, some values missing;
    -- not_applicable: no period this parser understands (e.g. a gas-only bill); failed: error
    status         TEXT    NOT NULL CHECK (status IN ('ok', 'partial', 'not_applicable', 'failed')),
    message        TEXT
);
CREATE INDEX extraction_runs_document ON extraction_runs (document_id, parser, id);

-- One row per billed period found in a document (a PDF can hold several:
-- electricity + gas, or two electricity periods).
CREATE TABLE billing_periods (
    id           INTEGER PRIMARY KEY,
    run_id       INTEGER NOT NULL REFERENCES extraction_runs (id) ON DELETE CASCADE,
    document_id  INTEGER NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,          -- position within the document, from 1
    utility      TEXT    NOT NULL CHECK (utility IN ('electricity', 'gas', 'water')),
    layout       TEXT    NOT NULL,          -- bill layout the parser recognised
    period_start TEXT    NOT NULL,
    period_end   TEXT    NOT NULL,
    issue_date   TEXT,                      -- NULL until parsers extract it
    quantity     REAL,                      -- total consumption, in unit
    unit         TEXT    NOT NULL,          -- kWh, Smc, m3
    total_eur    REAL,                      -- "totale bolletta" for this period
    UNIQUE (run_id, seq),
    CHECK (period_end >= period_start)
);

-- Other values read for a period, by name: consumption bands (f1_kwh, f23_kwh) and
-- cost lines named after the bill (materia_energia_eur, oneri_di_sistema_eur, ...).
-- value is NULL when the parser looked for the line and did not find it.
CREATE TABLE period_values (
    period_id INTEGER NOT NULL REFERENCES billing_periods (id) ON DELETE CASCADE,
    name      TEXT    NOT NULL,
    value     REAL,
    unit      TEXT    NOT NULL,
    PRIMARY KEY (period_id, name)
);

-- Consumption and cost spread evenly over the days of each period. Derived from the
-- current periods and rebuilt after every import; where periods overlap, the newer
-- one wins (later issue_date, else later period_end).
CREATE TABLE daily_usage (
    utility     TEXT    NOT NULL,
    day         TEXT    NOT NULL,
    period_id   INTEGER NOT NULL REFERENCES billing_periods (id) ON DELETE CASCADE,
    quantity    REAL    NOT NULL,
    unit        TEXT    NOT NULL,
    cost_eur    REAL,                       -- share of total_eur
    materia_eur REAL,                       -- share of the "materia" cost line
    PRIMARY KEY (utility, day)
);

-- Findings of `hera check`, rebuilt on every run.
CREATE TABLE check_results (
    id          INTEGER PRIMARY KEY,
    check_name  TEXT NOT NULL,
    severity    TEXT NOT NULL CHECK (severity IN ('error', 'warning', 'info')),
    document_id INTEGER REFERENCES documents (id) ON DELETE CASCADE,
    period_id   INTEGER REFERENCES billing_periods (id) ON DELETE CASCADE,
    message     TEXT NOT NULL
);

-- Latest extraction run of each document, per parser (each parser reads every document).
CREATE VIEW v_current_runs AS
SELECT r.*
FROM extraction_runs r
WHERE r.id = (SELECT MAX(id) FROM extraction_runs WHERE document_id = r.document_id AND parser = r.parser);

-- Periods from the current runs.
CREATE VIEW v_periods AS
SELECT p.id AS period_id,
       p.document_id,
       d.original_name,
       d.sha256,
       p.seq,
       p.utility,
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
JOIN documents d ON d.id = p.document_id;

-- Electricity periods with their bands and cost lines as columns.
CREATE VIEW v_electricity_periods AS
SELECT p.*,
       MAX(CASE WHEN v.name = 'f1_kwh' THEN v.value END)                    AS f1_kwh,
       MAX(CASE WHEN v.name = 'f23_kwh' THEN v.value END)                   AS f23_kwh,
       MAX(CASE WHEN v.name = 'materia_energia_eur' THEN v.value END)       AS materia_energia_eur,
       MAX(CASE WHEN v.name = 'trasporto_e_contatore_eur' THEN v.value END) AS trasporto_e_contatore_eur,
       MAX(CASE WHEN v.name = 'oneri_di_sistema_eur' THEN v.value END)      AS oneri_di_sistema_eur,
       MAX(CASE WHEN v.name = 'imposte_e_iva_eur' THEN v.value END)         AS imposte_e_iva_eur
FROM v_periods p
LEFT JOIN period_values v ON v.period_id = p.period_id
WHERE p.utility = 'electricity'
GROUP BY p.period_id;

-- Weekly totals: 52 weeks of 7 days counted from 1 January, so week N covers the same
-- dates every year; week 52 also takes 31 December (and 30 December in leap years).
-- Weeks with no billed day are absent. Cost columns are NULL if any day lacks a cost.
CREATE VIEW v_weekly_usage AS
SELECT utility,
       year,
       week,
       date(printf('%04d-01-01', year), printf('+%d days', (week - 1) * 7)) AS week_start,
       CASE WHEN week = 52 THEN printf('%04d-12-31', year)
            ELSE date(printf('%04d-01-01', year), printf('+%d days', week * 7 - 1)) END AS week_end,
       unit,
       SUM(quantity)                                                AS quantity,
       SUM(quantity) / COUNT(*)                                     AS quantity_per_day,
       CASE WHEN COUNT(cost_eur) = COUNT(*) THEN SUM(cost_eur) END       AS cost_eur,
       CASE WHEN COUNT(materia_eur) = COUNT(*) THEN SUM(materia_eur) END AS materia_eur,
       COUNT(*)                                                     AS days_covered,
       COUNT(DISTINCT period_id)                                    AS periods
FROM (SELECT *,
             CAST(strftime('%Y', day) AS INTEGER) AS year,
             MIN((CAST(strftime('%j', day) AS INTEGER) - 1) / 7 + 1, 52) AS week
      FROM daily_usage)
GROUP BY utility, year, week;

-- Yearly totals with coverage (share of the year's days that are billed).
CREATE VIEW v_yearly_usage AS
SELECT utility,
       CAST(strftime('%Y', day) AS INTEGER) AS year,
       unit,
       SUM(quantity)                                                AS quantity,
       CASE WHEN COUNT(cost_eur) = COUNT(*) THEN SUM(cost_eur) END       AS cost_eur,
       CASE WHEN COUNT(materia_eur) = COUNT(*) THEN SUM(materia_eur) END AS materia_eur,
       COUNT(*) AS days_covered,
       100.0 * COUNT(*) / (julianday(strftime('%Y', day) || '-12-31')
                           - julianday(strftime('%Y', day) || '-01-01') + 1) AS coverage_pct
FROM daily_usage
GROUP BY utility, year;
