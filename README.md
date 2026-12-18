# heracomm-invoice-analyzer

Household bill analyzer for the [HERA Italian Utility](https://www.gruppohera.it/) bill format.
It archives your bill PDFs, reads consumption and costs from them into a SQLite database,
checks the data for gaps and misreadings, and produces weekly and yearly charts.

Today it reads **electricity** bills. The database is ready for gas and water; their parsers
come next.

## Agent policy

Automated agent permissions and validation-command authorization are documented in [AGENTS.md](AGENTS.md).

## Install

You need [uv](https://docs.astral.sh/uv/). It installs a suitable Python (3.11 or later;
`.python-version` pins 3.13 for development) and the locked dependencies (`uv.lock`):

```
cd heracomm-invoice-analyzer
make venv          # same as: uv sync --locked
```

Then run the command as `uv run hera ...`, or activate `.venv` and run `hera ...`.

## Use

```
hera import ~/Documents/bollette          # PDFs, folders (searched recursively) or ZIP files
hera list                                 # the billed periods found
hera check                                # gaps, overlaps, misread values; exit code 1 on errors
hera report                               # weekly and yearly HTML pages in data/report/
hera export csv weekly --out weekly.csv   # also: periods, electricity-periods, daily, yearly, checks
```

`make run FOLDER=<folder>` runs `import` and `report` in one go.

- **Importing is safe to repeat.** Each PDF is copied into the archive under its SHA-256, so the
  same file is never imported twice, whatever its name; your originals are left untouched.
- **Nothing is silently zero.** A value the parser can't find is left empty and reported as a
  `partial` import; weekly costs touching it stay empty instead of looking low.
- **Overlapping bills** (e.g. a re-billing): the newer bill counts for the shared days.
- **New parser versions:** `hera reparse` reads the archived PDFs again; older results are kept.
- **A bill that isn't read correctly:** `hera dump-text <pdf>` prints the text the parser sees.
  It contains personal data: remove it before sharing.

## Data folder

Chosen with `--data-dir`, else `$HERA_DATA_DIR`, else `./data` (git-ignored):

```
data/
  hera.db          SQLite database
  pdfs/ab/ab…….pdf archived bills, named by SHA-256
  report/          output of `hera report`
```

### Reading the database (e.g. from Grafana)

The database runs in WAL mode, so other programs can read it while `hera` writes. Open it
read-only and use these views; they are the stable interface:

| View | One row per | Main columns |
|---|---|---|
| `v_periods` | billed period (all utilities) | `utility`, `period_start`, `period_end`, `days`, `quantity`, `unit`, `total_eur`, `original_name` |
| `v_electricity_periods` | electricity period | as above, plus `f1_kwh`, `f23_kwh`, `materia_energia_eur`, `trasporto_e_contatore_eur`, `oneri_di_sistema_eur`, `imposte_e_iva_eur` |
| `daily_usage` (table) | day | `utility`, `day`, `quantity`, `cost_eur`, `materia_eur` |
| `v_weekly_usage` | utility × year × week | `week_start`, `week_end`, `quantity`, `quantity_per_day`, `cost_eur`, `days_covered` |
| `v_yearly_usage` | utility × year | `quantity`, `cost_eur`, `days_covered`, `coverage_pct` |
| `check_results` (table) | finding of `hera check` | `check_name`, `severity`, `message` |

Each period is spread evenly over its days. Weeks are 7-day blocks counted from 1 January, so a
week number covers the same dates every year; week 52 also takes 31 December (and 30 December
in leap years). Dates are ISO text (`YYYY-MM-DD`).

## Development

```
make test          # same as: uv run --locked pytest
```

The schema lives in `src/hera_analyzer/migrations/` as numbered SQL files; add a new file to
change it, never edit an applied one. Tests build their own PDFs from hand-written bill text,
so they need no real bills.
