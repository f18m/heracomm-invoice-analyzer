# AGENTS.md

Rules for coding agents (and humans) working on this repository: how the project is laid
out, how to write Python here, what to check before handing over a change, and which
commands an agent may run without asking.

## Project

`hera` archives Hera utility bills (PDF), reads consumption and costs from them into SQLite,
checks the data and writes reports; it can also download the bills from Hera's portal.

```
src/hera_analyzer/
  cli/            command line (`hera ...`): App, one Command class per command, Console;
                  argument parsing and output only
  models.py       enums shared across the program (Utility, RunStatus, Severity, ...)
  config.py       DataDir: data folder (database, PDF archive, portal.toml)
  db.py           Database: SQLite connection and numbered migrations
  migrations/     NNNN_name.sql, applied in order; the v_* views are the read interface
  importer.py     Importer: archive PDFs, run the parsers; ExtractionStore: store the periods
  parsing/        BillParser and one subclass per utility (electricity, gas, water); hera.py
                  holds the helpers shared by the Hera layouts
  analysis.py     DailyUsage: daily usage table rebuilt from the periods
  checks.py       Checker and one Check class per check (gaps, overlaps, prices, partial reads)
  fixes.py        Fixer and one Fix class per repair of `hera check --fix` (duplicates, old readings)
  report.py       ReportWriter, SupplyReportBuilder: the report; templates/_report_*.j2 are its parts,
                  shared by the web UI's Reports tab and the standalone page (report.html.j2)
  static/         the vendored Plotly basic build, for both of them
  export.py       CsvExporter, PdfExporter
  portal.py       PortalClient: Hera portal API client
  sync.py         PortalSync, BillMatcher, PortalBillStore: portal bills -> archive
  readings.py     ReadingStore: portal meter readings and usage history; GapFiller: the days
                  no bill covers, filled from them into daily_usage
  jobs.py         SyncJob (inbox import + portal sync + checks + reports; its lock also keeps the
                  web UI's actions apart from a sync), SyncProgress, SyncRunStore
  notify.py       notifications after a sync run: RunNotices builds them, AppriseNotifier sends
  server/         `hera serve` (needs the `server` extra): HeraServer (FastAPI app, templates/*.j2,
                  static/ with the vendored htmx and sortable-tablesort, and the icons), DailyScheduler, Dashboard (the
                  pages' reads), ArchiveActions (import, reparse, check, fix, label, exports),
                  AgentPrompt (the Export page's prompt for AI agents)
Dockerfile, compose.yaml, docker/   the image and the Docker Compose setup for users (hera serve +
                  Grafana with its provisioned datasource and dashboards; tests/test_grafana.py runs
                  their queries); compose.dev.yaml builds from the checkout; `make compose-bundle`
                  packs what users download with each release
docs/configuration.md   every setting (environment, portal.toml); tests/test_docs.py keeps it complete
tests/            pytest; conftest.py builds made-up bills as PDFs
```

## Commands

Use uv; never install into the system Python.

| What | Command |
|---|---|
| set up | `uv sync --locked` (or `make venv`) |
| tests | `uv run --locked pytest` (or `make test`) |
| lint, format check, types | `make lint` (ruff check, ruff format --check, mypy) |
| fix formatting and safe lint issues | `uv run --locked ruff format && uv run --locked ruff check --fix` |
| run the program | `uv run --locked hera --data-dir <dir> ...` |

A change is ready when `make lint` and `make test` both pass. CI runs both on Python 3.11
to 3.15.

## Python style

Target Python 3.11+. Follow PEP 8 as enforced by ruff (line length 120); let `ruff format`
decide layout.

### Object-oriented by default

Model the program as objects with clear responsibilities:

- **Services and anything with state or configuration are classes**: the portal client,
  each parser, the importer, a sync run, a check, a report or export writer, the database
  access for one area, each CLI command. Pass collaborators in through `__init__`
  (dependency injection) so tests can hand in fakes; do not reach for module globals.
- **Values are dataclasses**: `@dataclass(frozen=True, slots=True)` for immutable records
  (a parsed period, a portal bill, a finding); plain `@dataclass(slots=True)` when a value is
  built up step by step (a report being filled in).
- **Closed sets of names are `enum.Enum`/`StrEnum`** (statuses, utilities, severities), not
  bare strings scattered through the code.
- **Shared behaviour is a base class or a `typing.Protocol`**, with a small, documented
  interface; prefer composition to deep inheritance (at most one level of concrete base).
- **Module-level functions are allowed only for small, pure helpers** with no state and no
  I/O (e.g. `italian_number("1.234,56")`), and for the `main()` entry point. Do not wrap such
  helpers in a class of static methods.
- Keep classes small and cohesive: if a class needs "and" to describe it, split it.

### Documentation

Every module, class, method and function has a docstring, Google style, tests included:

```python
def italian_number(text: str) -> float | None:
    """Convert an Italian-formatted number to a float.

    Args:
        text: The number as printed on a bill, e.g. "1.234,56".

    Returns:
        The value (1234.56), or None if the text is not a number.
    """
```

- First line: one sentence in the imperative ("Return ...", "Parse ..."), ending in a period.
- `Args:`, `Returns:`, `Raises:` (and `Yields:`) whenever they add information; a one-line
  docstring is enough for an obvious method or a test.
- Explain *why* in docstrings and comments (Hera's quirks, the bill line a regex reads), not
  what the next line of code does.
- Keep README.md in step with user-visible behaviour.

### Types

- Annotate every function, method and attribute; mypy runs in strict mode on `src/`.
- Use built-in generics and `X | None` (`list[str]`, `dict[str, float]`), `collections.abc`
  for abstract types, `pathlib.Path` for paths, `datetime.date` for days.
- No `Any` unless the data truly is untyped (raw JSON from the portal), and then only at
  the boundary: convert it into a dataclass right away.

### Errors, I/O and data

- Raise specific exceptions (subclass a module's base error, e.g. `PortalError`); never use
  a bare `except:` or swallow an exception silently.
- Keep I/O at the edges: parsers turn text into values, the CLI prints; core classes
  return values instead of printing.
- SQL lives in the migrations and in the class that owns the table; always use `?`
  parameters, never string formatting, for values.
- Never edit an applied migration: add a new numbered one.
- Money and quantities read from bills stay as printed (net, possibly negative); a value a
  parser cannot find is `None` and reported, never silently 0 (unless the bill shows it is 0,
  and then say why in a comment).

### Tests

- Every behaviour change comes with a test that fails without it; bug fixes start with that
  test.
- Test data is made up (see `conftest.py`): never put real bills, names, addresses, tax
  codes, POD/PDR or contract numbers in tests, fixtures, commits or PR text. The repository
  is public.
- Test through public interfaces; use fakes passed into constructors rather than patching
  internals where possible.

### Parsers

- A new bill layout needs a made-up fixture with the real bill's structure and a test.
- Bump the parser's `version` whenever its output can change, so `hera reparse` reads the
  archive again.

## Permissions

### Allowed without asking

Validation and read-only commands that do not modify user data or system configuration:

- `uv sync --locked`, `uv run --locked pytest ...`, `make test`, `make lint`
- `uv run --locked ruff check ...`, `uv run --locked ruff format ...`, `uv run --locked mypy ...`
- `python -m py_compile <file.py>`, `python -m compileall .`, `python -m pip check`
- `python -c "import <module>; print(<module>.__version__)"`, `<command> --help`
- `uv run --locked hera ...` against a throw-away `--data-dir` (e.g. under a temporary folder)
- `docker build .` and `docker compose config` (building locally; never pushing an image)

### Ask first

- destructive commands (mass deletions, `git reset --hard`, force pushes, dropping data)
- anything touching a real data folder, real bills or real portal accounts
- commands needing credentials or secrets
- changes to external infrastructure (GitHub settings, releases, CI secrets)

If there is any doubt about impact or destructiveness, stop and ask.
