[![GitHub Tag](https://img.shields.io/github/v/tag/f18m/heracomm-invoice-analyzer)](https://github.com/f18m/heracomm-invoice-analyzer/releases)
[![PyPI - Version](https://img.shields.io/pypi/v/heracomm-invoice-analyzer)](https://pypi.org/project/heracomm-invoice-analyzer/)
[![Docker Image](https://img.shields.io/badge/ghcr.io-heracomm--invoice--analyzer-blue?logo=docker)](https://github.com/f18m/heracomm-invoice-analyzer/pkgs/container/heracomm-invoice-analyzer)

# heracomm-invoice-analyzer

Household bill analyzer for the [HERA Italian Utility](https://www.gruppohera.it/) bill format.
It archives your bill PDFs, reads consumption and costs from them into a SQLite database,
checks the data for gaps and misreadings, and charts each year week by week against earlier years.

It reads **electricity**, **gas** and **water** bills, in Hera's older layout (gas pages inside
the electricity PDFs) and in the one used from late 2025 (one PDF per service), and keeps each
supply apart: every bill is filed under its meter point, the POD for electricity and the PDR
for gas, and for water (which has neither) its contract code, so several homes or contracts
can share one database. The waste (TARI) bill printed after a water bill is not read.

Use it in either of two ways, on the same data:

- **A command-line tool**, `hera`: import, check, report and export a collection of bills.
  Every step is a plain command with readable output and a SQLite database behind it, so a
  person or an AI agent can keep the collection organised and answer questions from it.
- **A self-hosted web application**, `hera serve`, running on your computer or on a home
  server: it downloads new bills from Hera's portal every day, and its [web UI](#web-application)
  does what the command line does. With Docker Compose it comes with
  [notifications](#notifications) and [Grafana dashboards](#grafana).

> [!IMPORTANT]
> This project is an independent work and is not associated with, sponsored by, or connected to the HERA company in any manner. HERA and all related trademarks, product names, and device names are trademarks or registered trademarks of HERA and remain the exclusive property of HERA.

## Install

Pick one of these:

- **pip** (Python 3.11 or later):

  ```
  pip install heracomm-invoice-analyzer             # the hera command line
  pip install 'heracomm-invoice-analyzer[server]'   # the same, plus the web application (hera serve)
  ```

- **Docker Compose**: the web application with its daily sync, notifications and Grafana, on
  any machine with Docker, e.g. a home server or a NAS. Each
  [release](https://github.com/f18m/heracomm-invoice-analyzer/releases) has a
  `hera-compose.tar.gz` with `compose.yaml`, `example.env` and Grafana's dashboards; the image
  (`ghcr.io/f18m/heracomm-invoice-analyzer`, amd64 and arm64) is published by this repository:

  ```
  mkdir hera && cd hera
  curl -fsSL https://github.com/f18m/heracomm-invoice-analyzer/releases/latest/download/hera-compose.tar.gz | tar xz
  cp example.env .env                            # your settings, e.g. HERA_EMAIL; see the comments
  mkdir -p data inbox secrets grafana            # owned by uid 1000, or set HERA_UID in .env
  printf '%s' 'a-long-ui-password' > secrets/ui_password
  printf '%s' 'your-hera-password' > secrets/hera_password
  echo 'ntfy://your-topic' > secrets/notify       # where to notify (see Notifications); empty: none
  docker compose up -d                           # web UI on :8080, Grafana on :3000
  ```

  To upgrade, extract the new release's bundle in the same folder and run `docker compose up -d`:
  it replaces `compose.yaml`, `example.env` and the dashboards, never `.env`, `secrets/` or your data.

Every setting, and the syntax of `portal.toml` for several Hera accounts, is in
[docs/configuration.md](docs/configuration.md). To work on the code, see [Development](#development).

## Use

```
hera import ~/Documents/bollette          # PDFs, ZIP files, or folders of them (searched recursively)
hera supplies                             # the supplies (POD/PDR) found
hera supplies label IT001E12345678 Casa   # a name shown instead of the code
hera list [--utility gas] [--supply Casa] # the billed periods found
hera check                                # gaps, overlaps, misread values; exit code 1 on errors
hera check --fix                          # first repair the simple ones: duplicate bills, old readings
hera report                               # the HTML report, data/report/index.html: a tab per supply
hera export csv weekly --out weekly.csv   # also: supplies, periods, electricity-periods,
                                          # gas-periods, daily, yearly, prices, checks; --out - for stdout
hera export pdfs --out ~/bollette         # the archived bills, as 2025-03-10_electricity-gas.pdf
                                          # (--source portal: only those the portal sync downloaded)
```

`make run FOLDER=<folder>` runs `import` and `report` in one go.

- **Getting the PDFs back out.** The archive names files by their SHA-256; `hera export pdfs`
  copies them to a folder named by issue date, utilities and supply labels (never a POD/PDR),
  e.g. to move the bills `hera portal sync` downloaded to another computer and `hera import`
  them there. Running it again copies only what is new and never overwrites a file.
- **Importing is safe to repeat.** Each PDF is copied into the archive under its SHA-256, so the
  same file is never imported twice, whatever its name; your originals are left untouched.
- **Nothing is silently zero.** A value the parser can't find is left empty and reported as a
  `partial` import; weekly costs touching it stay empty instead of looking low.
- **Overlapping bills add up.** A bill charges the actual consumption since the last reading
  plus an estimate up to its end date, minus what the previous bill had estimated for the same
  days ("Ricalcolo consumi già fatturati in acconto"). Its amounts are net, so all bills count.
  Spreading net amounts evenly can give a day a low or negative share; totals are exact. The
  same bill imported from two different files counts once (`hera check` flags it, `--fix` removes the copy).
- **Fixing what needs no decision.** `hera check --fix` removes the later copy of a bill imported
  twice and reads again the PDFs an older parser read (`hera reparse`), then checks. No total
  changes: the copy was not counted. Its PDF moves to `removed/` in the data folder, and the same
  file is not imported again if it is still in the inbox. A copy is left alone, and the reason
  printed, when it might hold something more: other periods, another issue date, a part that could
  not be read, or two bills that Hera's portal lists separately.
- **Adjustments.** A section with a cost but no consumption (e.g. "Altre partite" charged by an
  ARERA decision) is kept as an `adjustment`: in the yearly cost, not in the consumption charts.
- **New parser versions:** `hera reparse` reads the archived PDFs again; older results are kept.
  `hera check` says when it is needed, e.g. after an upgrade.
- **A bill that isn't read correctly:** `hera dump-text <pdf>` prints the text the parser sees.
  It contains personal data: remove it before sharing.

## Hera portal

`hera portal sync` downloads your bills from Hera's
[Servizi Online](https://servizionlineb2c.gruppohera.it/) portal and imports them:

```
hera portal login-check        # sign in and read the bill list; changes nothing
hera portal readings-check     # what usage and meter readings the portal holds; changes nothing
hera portal sync --dry-run     # what would be downloaded; changes nothing
hera portal sync               # download the missing bills and import them, then the readings
```

- **Accounts.** One login: set `HERA_EMAIL` and `HERA_PASSWORD` (or `HERA_PASSWORD_FILE`, a
  file holding the password, e.g. a Docker secret); in a terminal, missing values are asked for.
  Several logins (e.g. two homes): list them in `portal.toml` in the data folder. The password
  itself never goes in the file:

  ```toml
  [[account]]
  name = "casa"
  email = "you@example.com"
  password_file = "/run/secrets/hera_casa"

  [[account]]
  name = "mare"
  email = "someone@example.com"
  password_env = "HERA_PASSWORD_MARE"
  ```

  `--account casa` limits either command to one of them. All the keys and more examples are
  in [docs/configuration.md](docs/configuration.md#portaltoml-several-hera-accounts).
- **What is downloaded.** Bills for electricity, gas and water. Waste (TARI) and other services
  are listed but skipped. A bill you already imported from a file is recognised (same POD/PDR, or
  contract code for water, and issue date within 7 days; the codes come from the portal's
  contract list) and not downloaded again; run `--dry-run` first to see what will be,
  and why each of those bills matched none you imported.
  A failed download is tried again at the next sync, and makes the sync fail. A PDF the portal
  refuses to give (Hera does so for older bills) is only noted, as "no PDF
  offered by the portal", and asked for again next time. Each sync only downloads what is new, so it can run
  daily (e.g. from cron).
- **Cancelled bills.** Hera sometimes cancels a bill and issues another in its place; the portal
  marks it. Its PDF is kept, but its periods are not counted: `hera list` marks them and
  `hera check -v` lists them. If only part of a bundle is cancelled (say the gas, not the
  electricity), only that part is left out. A bill cancelled after it was synced is caught at
  the next sync.
- **Privacy.** The output holds dates, counts and a masked e-mail, never names, addresses,
  codes or tokens, and nothing about the login is stored. The password is sent only to Hera.
  `login-check --fields` prints the structure of the portal's records (names and types, no
  values); `login-check --pdf DIR` downloads the newest bill.
- **Meter readings fill the gaps.** After the bills, each sync reads every supply's usage history
  (one entry per billed period) and meter readings (the reading archive, and the "turbobilling"
  readings for electricity and gas), and stores them. They fill the days no bill covers, e.g. a
  bill whose PDF the portal no longer gives, or the weeks since the last bill: first from the
  usage history, else from the difference between two actual meter readings (at most 100 days
  apart, same meter) spread over the days between them. Billed days never change; estimated
  readings are stored but not used; gas meters count m³, taken as Smc. Filled days count as
  covered, have no cost, and show as dotted bars in the report (`days_filled` and
  `quantity_filled` in the views). A contract is read once one of its bills is imported (that
  is how its supply is known). Which sources hold data depends on the supply (distributor,
  meter, offer); `--no-readings` skips them, and a failure there is reported without failing
  the sync.
- **What the portal holds.** `readings-check [--fields]` asks, for every supply contract, every
  source of readings the portal may have (also each meter's last reading and the archive's
  Excel export) and prints counts, the years covered and the kinds of reading (actual or
  estimated) only; it never sends a self-reading. Sharing its output in an issue helps support
  more supplies.
- **Exit codes.** 3: a login was refused (the message says why); 4: the portal or a download
  failed. Other accounts are still synced.

It talks to the JSON API behind the portal (`myhera.gruppohera.it/api`, the one the MyHera app
uses), with the same calls the portal's web page makes, and only reads. Hera does not document
it: if Hera changes it, the command says which step broke.

## Web application

`hera serve` (what the Docker image runs) is a web UI to the archive that does what the
command line does, and keeps the archive up to date on its own: every day at `--sync-at`,
and whenever you press **Sync now**, it

1. imports the new PDFs (and ZIP files of them) dropped in the inbox folder (`--inbox`), if you set one;
2. downloads the new bills from the [Hera portal](#hera-portal), for every account;
3. rebuilds the daily usage, runs the checks and rewrites the reports.

Every table can be sorted: press a column's title, and again to reverse it.

**Overview.** A short note on what the program does, the last bill of each utility and when new
ones were last looked for, the check counts, your supplies and their reports.

![Overview page](docs/screenshots/overview.png)

**Periods.** Every billed period, newest first, with days, consumption and total cost,
filtered by utility or supply (code or label). Periods of cancelled bills are struck through.

![Periods page](docs/screenshots/periods.png)

**Supplies.** The supplies with their codes; give each a label (e.g. "Casa"), shown instead
of the code everywhere (`hera supplies label`).

**Data Consistency.** What `hera check` found: gaps between bills, overlaps, misread values, prices
out of line. **Run the checks now** runs them again; **Fix** repairs the simple ones, as
`hera check --fix` does.

![Data Consistency page](docs/screenshots/checks.png)

**Reports.** The report, always up to date with the archive: one tab per supply (electricity, gas, water) and,
for the year you pick (buttons, or the ← → keys):

- the usage of each of the 52 weeks of the year, on the same axes for every year; lighter bars
  are weeks a bill covers only in part;
- a **baseline** from the complete earlier years (the previous one, the last three or all of
  them): the average of each week, with the range of those years shaded;
- how much more or less you used, and spent, than the baseline over the same days: the latest
  weeks of a year are billed months later, so only the days billed so far count;
- for the latest year, while not fully billed, a **year-end estimate**: the days not billed yet
  follow the baseline, scaled by how the year has gone so far ("at this pace"), at the year's own
  cost per unit; it is a rough guide, with no weather model behind it;
- a running total against the baseline, the usage, cost and days billed, and the yearly totals;
- the **average price** you paid to buy each kWh, Smc or m³: the cost of the energy, gas or water
  itself, without transport, charges and taxes, over the units the year's bills sold you (see
  [`v_purchase_prices`](#reading-the-database-eg-from-grafana)).

The page's address keeps the tab, year and baseline (`/reports#gas-2/2025/3`), so a bookmark or
a refresh comes back to them. **Download for offline view** saves the report as one HTML file that
needs neither the server nor the internet, the same one `hera report` writes.

![Report](docs/screenshots/report.png)

**Import.** Upload bill PDFs or ZIP files of them (`hera import`); **Parse again** reads the
archive again with the current parsers (`hera reparse`), as the Data Consistency page asks after an upgrade.

![Import page](docs/screenshots/import.png)

**Export.** Each view of the database as CSV (`hera export csv`), the archived bills as a
ZIP with readable names (`hera export pdfs`), and how to point a Grafana at the database
(see [Grafana](#grafana)). **For Your AI agent** is a prompt to paste in an AI tool: it says how to
connect to this server, what each export holds and how to read it. It never contains the password.

![Export page](docs/screenshots/export.png)

**Schedule.** When the daily sync runs (`HERA_SYNC_AT`) and what it does, and the history of the
syncs, scheduled or manual, with what each one did and why it failed, if it did. Press **Sync now**
to sync right away: while it runs, the box shows the current step, a progress bar of the bills
checked, and how many bills were downloaded, their size and the download speed. The server's log
has the same, step by step.

![Schedule page](docs/screenshots/schedule.png)

The screenshots show made-up bills. The settings (listen address, schedule, inbox, password,
notifications) are in [docs/configuration.md](docs/configuration.md#web-application-hera-serve).

- **Password.** The browser asks for it (any user name). Without one, `hera serve` only
  listens on `127.0.0.1`. Behind a reverse proxy that does HTTPS and the login, set
  `HERA_UI_AUTH=off`. The UI itself is plain HTTP: reach it over your LAN or a VPN, don't
  expose it to the internet.
- **Actions take turns.** An import, reparse or check started from the UI waits for a running
  sync to end (and the other way round), since they write to the same database.
- **Image tags.** `:latest` is the newest commit on main, `:<version>` a release (the one the
  release bundle's `compose.yaml` uses), `:sha-<commit>` a fixed build.

### Notifications

After each sync, `hera serve` can tell you:

- **bills**: the new bills, one line per billed period, e.g.
  `electricity Casa 2026-05-01..2026-06-30: 414.8 kWh, 112.24 EUR`;
- **errors**: check errors the previous sync did not have (each one is sent once);
- **failure**: a sync that failed, with what went wrong.

They go through [Apprise](https://github.com/caronc/apprise/wiki), so almost any service
works: give one URL per line in `HERA_NOTIFY_FILE` (or space-separated in `HERA_NOTIFY`):

```
ntfy://my-hera-topic                         # ntfy.sh app; pick a topic nobody can guess
tgram://123456:bot-token/987654              # Telegram bot and chat
mailtos://user:app-password@gmail.com        # e-mail
```

`hera notify-test`, or the button on the Schedule page, sends a test message to them. `hera serve`
reads them when it starts:
restart it (`docker compose restart hera`) after changing them. A notification that can't
be sent is noted in the sync run, which still succeeds. Messages never carry a supply code
(POD, PDR, contract number), since the services are third parties: a supply is named by its
label (`hera supplies label`), or else by its utility.

### Grafana

`compose.yaml` runs Grafana on port 3000 (first login `admin`/`admin`) with the hera
database set up as a datasource and the dashboard **hera: usage and costs**: sync status
and check findings, then for the supply picked at the top its daily consumption (weekly
average), weekly cost, price per unit and yearly totals, and a yearly table of every supply.

![Grafana dashboard](docs/screenshots/grafana.png)

The dashboard is provisioned from `docker/grafana/provisioning/` (also in the release
bundle) and is read-only: to change
it, save a copy ("Save as") and edit that. To build your own panels, query the
[views](#reading-the-database-eg-from-grafana); time columns must be unix seconds, e.g.
`CAST(strftime('%s', week_start) AS INTEGER) AS time`. Grafana reads `hera.db` through the
[SQLite datasource](https://github.com/fr-ser/grafana-sqlite-datasource), which only runs
read queries; it shares the data folder read-write because SQLite in WAL mode writes
`hera.db-shm` even to read.

## Data folder

Chosen with `--data-dir`, else `$HERA_DATA_DIR`, else `./data` (git-ignored):

```
data/
  hera.db          SQLite database
  pdfs/ab/ab…….pdf archived bills, named by SHA-256
  portal.toml      Hera accounts for `hera portal` (optional, written by you)
  removed/         PDFs of the duplicate bills that `hera check --fix` removed
  report/          output of `hera report` (and of each `hera serve` sync): index.html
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
| `v_daily_usage` | supply × day | `supply_name`, `utility`, `day`, `quantity`, `unit`, `cost_eur`, `materia_eur`, `periods`, `filled_from` |
| `v_weekly_usage` | supply × year × week | `supply_name`, `week_start`, `week_end`, `quantity`, `quantity_per_day`, `cost_eur`, `days_covered`, `days_filled`, `quantity_filled` |
| `v_yearly_usage` | supply × year | `supply_name`, `quantity`, `cost_eur`, `adjustments_eur`, `total_cost_eur`, `days_covered`, `coverage_pct`, `days_filled`, `quantity_filled` |
| `v_portal_bills` | bill bundle listed by the portal | `account`, `issue_date`, `due_date`, `amount_eur`, `supply_codes`, `services`, `reversion_state`, `status` (`matched`/`downloaded`/`out_of_scope`/`unavailable`/`failed`), `original_name` |
| `v_cancelled_periods` | period of a bill Hera cancelled (not counted anywhere) | `period_id`, `reversion_state` |
| `v_purchase_prices` | billed period (cancelled bills and copies left out) | `supply_name`, `utility`, `period_start`, `period_end`, `unit`, `bought_eur`, `bought_quantity`, `price_eur` |
| `check_results` (table) | finding of `hera check` | `check_name`, `severity`, `message` |
| `v_sync_runs` | sync run of `hera serve`, newest first | `trigger` (`schedule`/`manual`), `started_at`, `finished_at`, `status` (`running`/`ok`/`failed`), `inbox_imported`, `downloaded`, `message`, `duration_s` |

Bills until 2022 print transport and system charges as one line: it is in
`trasporto_e_oneri_eur`, and the two separate columns are empty. `v_purchase_prices` has the cost
of the energy, gas or water itself: "di cui spesa per la vendita" of the "Quota per consumi" on bills
from late 2025; before, "Spesa per la materia" less its "Acconti", which can include a monthly fee
of the supplier that those bills do not print apart; "Quota acquedotto" for water, which is charged
on the volume before the previous estimate is taken off. Average it over several bills as
`SUM(bought_eur) / SUM(bought_quantity)`. Each period is spread evenly
over its days. Weeks are 7-day blocks counted from 1 January, so a
week number covers the same dates every year; week 52 also takes 31 December (and 30 December
in leap years). Dates are ISO text (`YYYY-MM-DD`).

## Development

You need [uv](https://docs.astral.sh/uv/). It installs a suitable Python (3.11 or later;
`.python-version` pins 3.13 for development) and the locked dependencies (`uv.lock`), the
frontend's included:

```
git clone https://github.com/f18m/heracomm-invoice-analyzer.git && cd heracomm-invoice-analyzer
make venv          # same as: uv sync --locked
uv run hera ...    # or activate .venv and run hera ...
make test          # same as: uv run --locked pytest
make lint          # ruff and mypy
```

How to write code for this repository (object-oriented Python, Google-style docstrings, types,
tests) and what automated agents may run without asking are in [AGENTS.md](AGENTS.md); it
applies to people and coding agents alike. A change is ready when `make lint` and `make test`
pass.

`compose.dev.yaml` builds the image from your checkout and runs it with Grafana, on
throw-away folders under `dev/`, reachable from this machine only and with no password:

```
mkdir -p dev/data dev/inbox dev/grafana        # put some PDFs in dev/inbox
docker compose -f compose.dev.yaml up --build  # web UI on http://127.0.0.1:8080, Grafana on :3000
```

The schema lives in `src/hera_analyzer/migrations/` as numbered SQL files; add a new file to
change it, never edit an applied one. Tests build their own PDFs from hand-written bill text,
so they need no real bills.

The version comes from the git tags (setuptools-scm): there is no version number to edit. To
release, tag a commit on main with the bare version, e.g. `git tag 0.9.0 && git push origin
0.9.0`; the tag build publishes the package to PyPI and the image as
`ghcr.io/f18m/heracomm-invoice-analyzer:0.9.0`. Publishing the GitHub release then attaches
the Docker Compose bundle (`make compose-bundle VERSION=0.9.0` builds it locally). Commits
after a tag get development versions such as `0.9.1.dev3+g1a2b3c4`, shown by `hera --version`
and the web UI.
