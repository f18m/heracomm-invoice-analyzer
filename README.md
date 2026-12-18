# heracomm-invoice-analyzer

Household bill analyzer for the [HERA Italian Utility](https://www.gruppohera.it/) bill format.
It archives your bill PDFs, reads consumption and costs from them into a SQLite database,
checks the data for gaps and misreadings, and produces weekly and yearly charts.

It reads **electricity** and **gas** bills (gas pages come inside the same PDFs), and keeps
each supply apart: every bill is filed under its meter point, the POD for electricity and the
PDR for gas, so several homes or contracts can share one database. Water bills come next.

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
hera supplies                             # the supplies (POD/PDR) found
hera supplies label IT001E12345678 Casa   # a name shown instead of the code
hera list [--utility gas] [--supply Casa] # the billed periods found
hera check                                # gaps, overlaps, misread values; exit code 1 on errors
hera report                               # weekly and yearly HTML pages per supply, in data/report/
hera export csv weekly --out weekly.csv   # also: supplies, periods, electricity-periods,
                                          # gas-periods, daily, yearly, checks; --out - for stdout
```

`make run FOLDER=<folder>` runs `import` and `report` in one go.

- **Importing is safe to repeat.** Each PDF is copied into the archive under its SHA-256, so the
  same file is never imported twice, whatever its name; your originals are left untouched.
- **Nothing is silently zero.** A value the parser can't find is left empty and reported as a
  `partial` import; weekly costs touching it stay empty instead of looking low.
- **Overlapping bills add up.** A bill charges the actual consumption since the last reading
  plus an estimate up to its end date, minus what the previous bill had estimated for the same
  days ("Ricalcolo consumi già fatturati in acconto"). Its amounts are net, so all bills count.
  Spreading net amounts evenly can give a day a low or negative share; totals are exact. The
  same bill imported from two different files counts once (`hera check` flags it).
- **Adjustments.** A section with a cost but no consumption (e.g. "Altre partite" charged by an
  ARERA decision) is kept as an `adjustment`: in the yearly cost, not in the consumption charts.
- **New parser versions:** `hera reparse` reads the archived PDFs again; older results are kept.
  `hera check` says when it is needed, e.g. after an upgrade.
- **A bill that isn't read correctly:** `hera dump-text <pdf>` prints the text the parser sees.
  It contains personal data: remove it before sharing.

## Hera portal (preview)

Downloading bills from Hera's [Servizi Online](https://servizionlineb2c.gruppohera.it/) portal
is coming. For now one command checks that the sign-in works with your account:

```
export HERA_EMAIL=you@example.com
read -rs HERA_PASSWORD && export HERA_PASSWORD   # or HERA_PASSWORD_FILE=/run/secrets/hera
hera portal login-check                  # sign in, read the bill list; changes nothing
hera portal login-check --fields         # also the field names of the portal's records
hera portal login-check --pdf /tmp/hera  # also download the newest bill's PDF
```

Without the variables, in a terminal, it asks. It prints counts and dates, never names,
addresses, codes or tokens, and stores nothing; the password is sent only to Hera. Exit code 3
means the login was refused (the message says why), 4 that a later step failed.

It talks to the JSON API behind the portal (`myhera.gruppohera.it/api`, the one the MyHera app
uses), the same calls the portal's web page makes. Hera does not document it: if Hera changes
it, the command says which step broke.

## Data folder

Chosen with `--data-dir`, else `$HERA_DATA_DIR`, else `./data` (git-ignored):

```
data/
  hera.db          SQLite database
  pdfs/ab/ab…….pdf archived bills, named by SHA-256
  report/          output of `hera report`, one folder per supply
```

### Reading the database (e.g. from Grafana)

The database runs in WAL mode, so other programs can read it while `hera` writes. Open it
read-only and use these views; they are the stable interface:

| View | One row per | Main columns |
|---|---|---|
| `v_supplies` | supply (POD or PDR) | `supply_id`, `utility`, `code`, `label`, `name` (label, else code), `first_day`, `last_day` |
| `v_periods` | billed period (all utilities) | `utility`, `supply_id`, `supply_code`, `supply_name`, `kind` (`usage`/`adjustment`), `period_start`, `period_end`, `days`, `issue_date`, `quantity`, `unit`, `total_eur`, `original_name` |
| `v_electricity_periods` | electricity period | as above, plus `f1_kwh`, `f23_kwh`, `materia_energia_eur`, `trasporto_e_contatore_eur`, `oneri_di_sistema_eur`, `trasporto_e_oneri_eur`, `imposte_e_iva_eur` |
| `v_gas_periods` | gas period | as `v_periods`, plus `materia_gas_eur`, `trasporto_e_contatore_eur`, `oneri_di_sistema_eur`, `trasporto_e_oneri_eur`, `imposte_e_iva_eur` |
| `v_daily_usage` | supply × day | `supply_name`, `utility`, `day`, `quantity`, `unit`, `cost_eur`, `materia_eur`, `periods` |
| `v_weekly_usage` | supply × year × week | `supply_name`, `week_start`, `week_end`, `quantity`, `quantity_per_day`, `cost_eur`, `days_covered` |
| `v_yearly_usage` | supply × year | `supply_name`, `quantity`, `cost_eur`, `adjustments_eur`, `total_cost_eur`, `days_covered`, `coverage_pct` |
| `check_results` (table) | finding of `hera check` | `check_name`, `severity`, `message` |

Bills until 2022 print transport and system charges as one line: it is in
`trasporto_e_oneri_eur`, and the two separate columns are empty. Each period is spread evenly
over its days. Weeks are 7-day blocks counted from 1 January, so a
week number covers the same dates every year; week 52 also takes 31 December (and 30 December
in leap years). Dates are ISO text (`YYYY-MM-DD`).

## Development

```
make test          # same as: uv run --locked pytest
```

The schema lives in `src/hera_analyzer/migrations/` as numbered SQL files; add a new file to
change it, never edit an applied one. Tests build their own PDFs from hand-written bill text,
so they need no real bills.
