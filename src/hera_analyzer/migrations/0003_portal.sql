-- Bills listed by Hera's portal (`hera portal sync`), and cancelled bills.
--
-- Hera sometimes cancels a bill ("storno") and issues another in its place. The portal
-- marks the cancelled bill REVERSED, or PARTIALLY_REVERSED when only some services of a
-- bundle are cancelled (each cancelled service then names the document that reversed it).
-- The periods of a cancelled bill stay in the database but are not counted.

-- One row per bill bundle (plico) the portal lists. A bundle can bill several services
-- (electricity, gas, water, waste...) and is one PDF.
CREATE TABLE portal_bills (
    id                 INTEGER PRIMARY KEY,
    account            TEXT    NOT NULL,          -- account name from portal.toml ("default" without it)
    profile_id         TEXT    NOT NULL,          -- the portal's customer profile
    bill_id_refs       TEXT    NOT NULL,          -- the portal's bill reference(s), used to download the PDF
    issue_date         TEXT,
    due_date           TEXT,
    amount_eur         REAL,
    supply_codes       TEXT,                      -- POD/PDR codes, comma-separated
    document_type      TEXT,
    document_available INTEGER,                   -- 1 if the portal offers the PDF
    reversion_state    TEXT,                      -- NOT_REVERSED, REVERSED, PARTIALLY_REVERSED, UNKNOWN
    -- out_of_scope: only services this program does not read (waste/TARI, other);
    -- matched: already imported from a file; downloaded: fetched and imported by the sync;
    -- unavailable: the portal has no PDF for it; failed: the download or import failed
    status             TEXT    NOT NULL CHECK (status IN ('out_of_scope', 'matched', 'downloaded', 'unavailable', 'failed')),
    message            TEXT,
    document_id        INTEGER REFERENCES documents (id) ON DELETE SET NULL,
    first_seen         TEXT    NOT NULL,
    last_seen          TEXT    NOT NULL,
    UNIQUE (account, profile_id, bill_id_refs)
);
CREATE INDEX portal_bills_document ON portal_bills (document_id);

-- The services billed in a bundle, as the portal lists them. Rewritten at every sync,
-- since a bill can be cancelled after it was first seen.
CREATE TABLE portal_bill_services (
    portal_bill_id     INTEGER NOT NULL REFERENCES portal_bills (id) ON DELETE CASCADE,
    type               TEXT    NOT NULL,          -- ELECTRIC, GAS, WATER, ENVIRONMENT, OTHER
    utility            TEXT,                      -- electricity, gas, water; NULL for the others
    bill_id_ref        TEXT,
    amount_eur         REAL,
    reverser_bill_id   TEXT,                      -- set when this part was cancelled
    reverser_bill_date TEXT
);
CREATE INDEX portal_bill_services_bill ON portal_bill_services (portal_bill_id);

-- Periods of cancelled bills: the bundle is REVERSED, or the period's utility is a
-- cancelled part of a PARTIALLY_REVERSED one. They are left out of every total.
CREATE VIEW v_cancelled_periods AS
SELECT p.period_id,
       MIN(b.id)              AS portal_bill_id,
       MIN(b.reversion_state) AS reversion_state
FROM v_periods p
JOIN portal_bills b ON b.document_id = p.document_id
WHERE b.reversion_state = 'REVERSED'
   OR EXISTS (SELECT 1 FROM portal_bill_services s
               WHERE s.portal_bill_id = b.id AND s.utility = p.utility AND s.reverser_bill_id IS NOT NULL)
GROUP BY p.period_id;

-- The portal's bills with their services, for dashboards (no profile ids).
CREATE VIEW v_portal_bills AS
SELECT b.id AS portal_bill_id,
       b.account,
       b.issue_date,
       b.due_date,
       b.amount_eur,
       b.supply_codes,
       (SELECT group_concat(type, ',') FROM (SELECT DISTINCT type FROM portal_bill_services
                                              WHERE portal_bill_id = b.id ORDER BY type)) AS services,
       b.reversion_state,
       b.status,
       b.message,
       b.document_id,
       d.original_name,
       b.last_seen
FROM portal_bills b
LEFT JOIN documents d ON d.id = b.document_id;

-- Same as before, without the adjustments of cancelled bills.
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
