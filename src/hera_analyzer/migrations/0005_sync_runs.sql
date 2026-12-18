-- Runs of the sync job of `hera serve`: the inbox import and the portal sync of every
-- account, started by the daily schedule or by the "Sync now" button. The web UI shows
-- them, and Grafana can alert when the last good run is too old.

CREATE TABLE sync_runs (
    id                 INTEGER PRIMARY KEY,
    trigger            TEXT    NOT NULL CHECK (trigger IN ('schedule', 'manual')),
    started_at         TEXT    NOT NULL,          -- UTC, ISO 8601
    finished_at        TEXT,                      -- NULL while running (or if the server stopped mid-run)
    -- running; ok; failed: an account could not sign in or list its bills, a download
    -- failed, or the run itself crashed (see message)
    status             TEXT    NOT NULL CHECK (status IN ('running', 'ok', 'failed')),
    inbox_imported     INTEGER NOT NULL DEFAULT 0, -- new PDFs imported from the inbox folder
    downloaded         INTEGER NOT NULL DEFAULT 0, -- bills downloaded from the portal
    message            TEXT                       -- one line per account or problem, for people
);
CREATE INDEX sync_runs_started ON sync_runs (started_at);

-- The runs, newest first, with their duration in seconds.
CREATE VIEW v_sync_runs AS
SELECT
    id,
    trigger,
    started_at,
    finished_at,
    status,
    inbox_imported,
    downloaded,
    message,
    CAST(ROUND((julianday(finished_at) - julianday(started_at)) * 86400) AS INTEGER) AS duration_s
FROM sync_runs
ORDER BY started_at DESC, id DESC;
