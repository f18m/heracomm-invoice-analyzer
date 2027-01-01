"""The HTML report: one page with a tab per supply, its weeks, its years and a baseline.

The web UI shows it in its Reports tab; `hera report` and the tab's download button write it as
one standalone file (report/index.html), with Plotly inside, that works offline. It embeds all
its data as JSON and draws it with Plotly. Every number on it is worked out here, so the page
only picks what to show:

- weeks are the 52 slices of a calendar year used by v_weekly_usage (week 52 runs to
  31 December), so every year's chart has the same x axis;
- the baseline of a year is built from the complete years before it (at least
  MIN_YEARLY_COVERAGE_PCT of their days billed): the previous one, the last three, or all.
  Each week of the baseline is that week's usage per day in those years, times the days of
  the week;
- the comparison with the baseline covers only the days billed in the selected year
  ("same days"), since the latest weeks are billed months later, if at all; with
  MAX_UNRELIABLE_WEEKS weeks or fewer to compare there is no comparison at all;
- the year-end estimate of a supply's latest year, while not fully billed, fills its unbilled
  days with the baseline scaled by how far the year runs from it so far ("at this pace"),
  and prices them at the year's own cost per unit, all charges included;
- the average price of a year is that of the energy, gas or water itself (v_purchase_prices):
  what its bills charge for it, over the units bought.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from importlib import resources
from pathlib import Path

from jinja2 import Environment, PackageLoader, select_autoescape

from hera_analyzer import PROJECT_URL, __version__

PAGE = "index.html"
# the basic build of Plotly (bars and lines), in static/: the web UI serves it, the standalone page holds it
PLOTLY = "plotly-basic.min.js"
# pages of the reports before 0.10, removed when the new page is written
OLD_PAGES = ("consumi_settimanali.html", "consumi_annuali.html")
WEEKS = 52
# a year counts as complete, for the yearly chart and as a baseline, with this share of days billed
MIN_YEARLY_COVERAGE_PCT = 90
UTILITY_TITLE = {"electricity": "Electricity", "gas": "Gas", "water": "Water"}
# a year compared over this many weeks or fewer gets no comparison: it would not be reliable
MAX_UNRELIABLE_WEEKS = 5
# the baselines offered on the page: key -> how many complete earlier years (None: all)
BASELINE_CHOICES: dict[str, int | None] = {"1": 1, "3": 3, "all": None}


def round_eur(value: float | None) -> float | None:
    """Round an amount to the cent, keeping None."""
    return round(value, 2) if value is not None else None


def round_qty(value: float | None) -> float | None:
    """Round a quantity to three decimals, keeping None."""
    return round(value, 3) if value is not None else None


def week_bounds(year: int, week: int) -> tuple[date, date]:
    """Return the first and last day of a week of a year, as v_weekly_usage counts them.

    Args:
        year: The year.
        week: 1 to 52; week n starts on day 7(n-1)+1 of the year, and week 52 takes the
            last 8 or 9 days.

    Returns:
        The first and last day, both included.
    """
    start = date(year, 1, 1) + timedelta(days=7 * (week - 1))
    end = date(year, 12, 31) if week == WEEKS else start + timedelta(days=6)
    return start, end


def tab_key(supply: sqlite3.Row) -> str:
    """Return a supply's tab id in the report's address (/reports#gas-3)."""
    return f"{supply['utility']}-{supply['supply_id']}"


def change_pct(value: float, reference: float) -> float | None:
    """Return how much value is above (+) or below (-) reference, in percent; None for a zero reference."""
    return round(100 * (value - reference) / abs(reference), 1) if reference else None


@dataclass(frozen=True, slots=True)
class YearWeeks:
    """One supply's 52 weeks of one year. Lists are indexed by week - 1.

    Attributes:
        year: The year.
        quantity: Usage per week; None for a week with no day billed.
        cost: Cost per week (billed usage, without cost-only adjustments); None when
            unknown for some billed day of the week.
        days: Days of each week covered by a bill.
        length: Days in each week (7; 8 or 9 for week 52).
        start: First day of each week, ISO format.
        last_day: The last day billed in the year, ISO format.
        days_billed: Days of the year covered by a bill.
        days_in_year: 365 or 366.
        quantity_total: Usage over the billed days.
        cost_total: Cost of the billed days; when a bill lacks its cost, of the weeks whose
            cost is known.
        cost_weeks_quantity: Usage of those same days (or weeks), for the cost per unit.
        filled: Per week, the usage of its days no bill covers that the portal's usage history
            or meter readings filled (included in quantity); None for none.
        days_filled: Days of the year filled so (included in days and days_billed).
        purchase_price: The average price paid for each unit of energy, gas or water itself,
            without transport, charges and taxes, weighted by usage; None when unknown.
        purchase_bills: The billed periods it is averaged over.
    """

    year: int
    quantity: list[float | None]
    cost: list[float | None]
    days: list[int]
    length: list[int]
    start: list[str]
    last_day: str
    days_billed: int
    days_in_year: int
    quantity_total: float
    cost_total: float | None
    cost_weeks_quantity: float
    filled: list[float | None] = field(default_factory=list)
    days_filled: int = 0
    purchase_price: float | None = None
    purchase_bills: int = 0


@dataclass(frozen=True, slots=True)
class Comparison:
    """A year's billed days against the baseline over the same days.

    Attributes:
        until: The last day billed in the year, ISO format.
        weeks: Weeks compared (billed in the year, and in at least one baseline year).
        quantity: The year's usage over those weeks.
        baseline_quantity: The baseline's usage over the same days.
        change_pct: quantity against baseline_quantity, in percent.
        cost: The year's cost over the weeks whose cost is known on both sides.
        baseline_cost: The baseline's cost over the same days.
        cost_change_eur: cost - baseline_cost.
    """

    until: str
    weeks: int
    quantity: float
    baseline_quantity: float
    change_pct: float | None
    cost: float | None
    baseline_cost: float | None
    cost_change_eur: float | None


@dataclass(frozen=True, slots=True)
class Projection:
    """Where a year not fully billed is heading, at the pace of its billed days.

    Attributes:
        quantity: The estimated usage of the whole year: billed plus estimated.
        billed_quantity: The usage billed so far.
        estimated_quantity: The estimate for the days not billed yet.
        estimated_days: The days not billed yet.
        cost: The estimated cost of the whole year at the year's cost per unit, all charges
            included; None when no cost is known.
        baseline_quantity: The baseline's usage of the whole year; None when some week
            has no baseline.
        change_pct: quantity against baseline_quantity, in percent.
        expected: Per week, the estimate for its days not billed (0 for a week fully billed).
    """

    quantity: float
    billed_quantity: float
    estimated_quantity: float
    estimated_days: int
    cost: float | None
    baseline_quantity: float | None
    change_pct: float | None
    expected: list[float]


@dataclass(frozen=True, slots=True)
class Baseline:
    """What the earlier years say a year's weeks should look like.

    Attributes:
        years: The complete earlier years it is built from, oldest first.
        mean: Per week, their average usage scaled to the week's length; None where no
            baseline year has data.
        low: Per week, the lowest of them.
        high: Per week, the highest of them.
        same_days: Per week, their average usage over the days billed in the selected year.
        compared_weeks: Weeks billed in the selected year and in at least one baseline year.
        comparison: The selected year against it; None when compared_weeks is
            MAX_UNRELIABLE_WEEKS or fewer, as so few weeks say too little.
        projection: The year-end estimate; only for a supply's latest year, while it is not
            fully billed and has a comparison.
    """

    years: list[int]
    mean: list[float | None]
    low: list[float | None]
    high: list[float | None]
    same_days: list[float | None]
    compared_weeks: int
    comparison: Comparison | None
    projection: Projection | None = None


@dataclass(frozen=True, slots=True)
class YearTotal:
    """One supply's totals for one year.

    Attributes:
        year: The year.
        quantity: Usage.
        cost: Cost, cost-only adjustments included; None when unknown for some day.
        coverage_pct: Share of the year's days billed.
        complete: Whether coverage_pct reaches MIN_YEARLY_COVERAGE_PCT.
    """

    year: int
    quantity: float
    cost: float | None
    coverage_pct: float
    complete: bool


@dataclass(frozen=True, slots=True)
class SupplyReport:
    """Everything the page shows for one supply.

    Attributes:
        key: The tab's id in the page's address, e.g. "gas-3".
        utility: electricity, gas or water.
        title: The tab's title, e.g. "Gas" or "Gas - Casa mare".
        name: The supply's label, else its code.
        unit: The unit of its usage (kWh, Smc, m³...).
        years: Its weeks, per year.
        totals: Its yearly totals, oldest first.
        baselines: Per year, then per BASELINE_CHOICES key, the baseline; None when there
            are no complete earlier years.
    """

    key: str
    utility: str
    title: str
    name: str
    unit: str
    years: dict[int, YearWeeks]
    totals: list[YearTotal]
    baselines: dict[int, dict[str, Baseline | None]]


class SupplyReportBuilder:
    """Works out a supply's weeks, yearly totals and baselines from the database."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Read from this database (daily_usage must be up to date).

        Args:
            conn: The database connection.
        """
        self.conn = conn

    def build(self, supply: sqlite3.Row, title: str) -> SupplyReport:
        """Return the report of one supply.

        Args:
            supply: Its row of v_supplies.
            title: The title of its tab.

        Returns:
            The report.
        """
        supply_id = supply["supply_id"]
        unit = self.conn.execute("SELECT unit FROM daily_usage WHERE supply_id = ? LIMIT 1", (supply_id,)).fetchone()[0]
        years = self.weeks(supply_id)
        totals = self.totals(supply_id)
        complete = [t.year for t in totals if t.complete]
        latest = max(years)
        baselines: dict[int, dict[str, Baseline | None]] = {}
        for year, weeks in years.items():
            baselines[year] = {}
            for key, count in BASELINE_CHOICES.items():
                baseline = self.baseline(weeks, [years[y] for y in self.baseline_years(year, complete, count)])
                if baseline and year == latest:
                    baseline = replace(baseline, projection=self.projection(weeks, baseline))
                baselines[year][key] = baseline
        return SupplyReport(
            tab_key(supply),
            supply["utility"],
            title,
            supply["name"],
            unit,
            years,
            totals,
            baselines,
        )

    def weeks(self, supply_id: int) -> dict[int, YearWeeks]:
        """Return the supply's 52 weeks of every year it has a billed day in."""
        rows: dict[int, dict[int, sqlite3.Row]] = {}
        for w in self.conn.execute("SELECT * FROM v_weekly_usage WHERE supply_id = ?", (supply_id,)):
            rows.setdefault(w["year"], {})[w["week"]] = w
        last_days = dict(
            self.conn.execute(
                "SELECT CAST(strftime('%Y', day) AS INTEGER), MAX(day) FROM daily_usage WHERE supply_id = ? GROUP BY 1",
                (supply_id,),
            ).fetchall()
        )
        # the cost and usage of each year's billed days, when every bill has its cost
        billed_cost = {
            r["year"]: (r["cost_eur"], r["quantity"] - r["quantity_filled"])
            for r in self.conn.execute(
                "SELECT year, cost_eur, quantity, quantity_filled FROM v_yearly_usage"
                " WHERE supply_id = ? AND cost_eur IS NOT NULL",
                (supply_id,),
            )
        }
        prices = self.purchase_prices(supply_id)
        years = {}
        for year, by_week in sorted(rows.items()):
            quantity: list[float | None] = []
            cost: list[float | None] = []
            filled: list[float | None] = []
            days, length, start = [], [], []
            cost_total, cost_quantity, any_cost = 0.0, 0.0, False
            for week in range(1, WEEKS + 1):
                first, last = week_bounds(year, week)
                length.append((last - first).days + 1)
                start.append(first.isoformat())
                row = by_week.get(week)
                quantity.append(round_qty(row["quantity"]) if row else None)
                cost.append(round_eur(row["cost_eur"]) if row else None)
                days.append(row["days_covered"] if row else 0)
                filled.append(round_qty(row["quantity_filled"]) if row and row["days_filled"] else None)
                if row and row["cost_eur"] is not None:
                    cost_total += row["cost_eur"]
                    cost_quantity += row["quantity"]
                    any_cost = True
            if year in billed_cost:
                cost_total, cost_quantity = billed_cost[year]
                any_cost = True
            years[year] = YearWeeks(
                year,
                quantity,
                cost,
                days,
                length,
                start,
                last_days[year],
                sum(days),
                sum(length),
                round(sum(r["quantity"] for r in by_week.values()), 3),
                round_eur(cost_total) if any_cost else None,
                round(cost_quantity, 3),
                filled,
                sum(r["days_filled"] for r in by_week.values()),
                *prices.get(year, (None, 0)),
            )
        return years

    def purchase_prices(self, supply_id: int) -> dict[int, tuple[float | None, int]]:
        """Return the average price paid for the energy, gas or water itself, per year.

        It is the cost over the units bought, so a large bill counts more than a small one. A
        bill across two years counts in each for its share of days, as its usage does.

        Args:
            supply_id: The supply.

        Returns:
            Per year, the price per unit and the number of billed periods it comes from. The
            price is None when the year's bills net out to no usage.
        """
        sums: dict[int, tuple[float, float, int]] = {}
        for p in self.conn.execute(
            "SELECT period_start, period_end, days, bought_eur, bought_quantity FROM v_purchase_prices"
            " WHERE supply_id = ? AND bought_eur IS NOT NULL AND bought_quantity IS NOT NULL",
            (supply_id,),
        ):
            start, end = date.fromisoformat(p["period_start"]), date.fromisoformat(p["period_end"])
            for year in range(start.year, end.year + 1):
                days = (min(end, date(year, 12, 31)) - max(start, date(year, 1, 1))).days + 1
                cost, quantity, bills = sums.get(year, (0.0, 0.0, 0))
                share = days / p["days"]
                sums[year] = (cost + p["bought_eur"] * share, quantity + p["bought_quantity"] * share, bills + 1)
        return {
            year: (round(cost / quantity, 4) if quantity > 0 else None, bills)
            for year, (cost, quantity, bills) in sums.items()
        }

    def totals(self, supply_id: int) -> list[YearTotal]:
        """Return the supply's yearly totals, oldest first."""
        return [
            YearTotal(
                r["year"],
                round(r["quantity"], 3),
                round_eur(r["total_cost_eur"]),
                round(r["coverage_pct"], 1),
                r["coverage_pct"] >= MIN_YEARLY_COVERAGE_PCT,
            )
            for r in self.conn.execute("SELECT * FROM v_yearly_usage WHERE supply_id = ? ORDER BY year", (supply_id,))
        ]

    @staticmethod
    def baseline_years(year: int, complete: list[int], count: int | None) -> list[int]:
        """Return the complete years before this one that make its baseline, oldest first.

        Args:
            year: The year to compare.
            complete: The supply's complete years.
            count: How many of the most recent ones; None for all.

        Returns:
            The years; empty when there is none.
        """
        earlier = sorted(y for y in complete if y < year)
        return earlier if count is None else earlier[-count:]

    @staticmethod
    def baseline(selected: YearWeeks, earlier: list[YearWeeks]) -> Baseline | None:
        """Return the baseline of a year built from these earlier years.

        A week of an earlier year counts through its usage per billed day, so a week that
        year billed only in part still says how much a day of it took.

        Args:
            selected: The year to compare.
            earlier: The years to build the baseline from.

        Returns:
            The baseline, or None without earlier years.
        """
        if not earlier:
            return None
        mean: list[float | None] = []
        low: list[float | None] = []
        high: list[float | None] = []
        same_days: list[float | None] = []
        quantity = baseline_quantity = 0.0
        cost = baseline_cost = 0.0
        compared = costed = 0
        for i in range(WEEKS):
            rates = [q / y.days[i] for y in earlier if (q := y.quantity[i]) is not None and y.days[i]]
            cost_rates = [c / y.days[i] for y in earlier if (c := y.cost[i]) is not None and y.days[i]]
            if not rates:
                mean.append(None)
                low.append(None)
                high.append(None)
                same_days.append(None)
                continue
            per_day = sum(rates) / len(rates)
            mean.append(round(per_day * selected.length[i], 3))
            low.append(round(min(rates) * selected.length[i], 3))
            high.append(round(max(rates) * selected.length[i], 3))
            billed = selected.days[i]
            same_days.append(round(per_day * billed, 3) if billed else None)
            week_quantity = selected.quantity[i]
            if billed and week_quantity is not None:
                compared += 1
                quantity += week_quantity
                baseline_quantity += per_day * billed
                week_cost = selected.cost[i]
                if week_cost is not None and cost_rates:
                    costed += 1
                    cost += week_cost
                    baseline_cost += sum(cost_rates) / len(cost_rates) * billed
        comparison = None
        if compared > MAX_UNRELIABLE_WEEKS:
            comparison = Comparison(
                selected.last_day,
                compared,
                round(quantity, 3),
                round(baseline_quantity, 3),
                change_pct(quantity, baseline_quantity),
                round_eur(cost) if costed else None,
                round_eur(baseline_cost) if costed else None,
                round_eur(cost - baseline_cost) if costed else None,
            )
        return Baseline([y.year for y in earlier], mean, low, high, same_days, compared, comparison)

    @staticmethod
    def projection(selected: YearWeeks, baseline: Baseline) -> Projection | None:
        """Return where a year not fully billed is heading, at the pace of its billed days.

        Each day not billed yet (at the end of the year, or in a gap) gets the baseline's
        usage of that day, times the year's usage against the baseline over the days compared.

        Args:
            selected: The year.
            baseline: Its baseline, with its comparison.

        Returns:
            The estimate; None when the year is fully billed, has no comparison, its
            baseline is zero, or a day not billed falls in a week without baseline.
        """
        comparison = baseline.comparison
        if comparison is None or selected.days_billed >= selected.days_in_year or not comparison.baseline_quantity:
            return None
        pace = comparison.quantity / comparison.baseline_quantity
        expected: list[float] = []
        for mean, length, days in zip(baseline.mean, selected.length, selected.days, strict=True):
            missing = length - days
            if not missing:
                expected.append(0.0)
            elif mean is None:
                return None
            else:
                expected.append(round(mean / length * missing * pace, 3))
        estimated = sum(expected)
        quantity = selected.quantity_total + estimated
        price = (
            selected.cost_total / selected.cost_weeks_quantity
            if selected.cost_total is not None and selected.cost_weeks_quantity
            else None
        )
        whole_baseline = sum(m for m in baseline.mean if m is not None) if None not in baseline.mean else None
        return Projection(
            round(quantity, 3),
            selected.quantity_total,
            round(estimated, 3),
            selected.days_in_year - selected.days_billed,
            round_eur(price * quantity) if price is not None else None,
            round(whole_baseline, 3) if whole_baseline is not None else None,
            change_pct(quantity, whole_baseline) if whole_baseline else None,
            expected,
        )


class ReportWriter:
    """Writes report/index.html: every supply's tab, built by SupplyReportBuilder."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        env: Environment | None = None,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        """Read from this database.

        Args:
            conn: The database connection (daily_usage must be up to date).
            env: The Jinja2 environment (default: the package's templates).
            now: The clock, for the time printed in the page's footer; tests pass a fake.
        """
        self.conn = conn
        self.env = env or Environment(
            loader=PackageLoader("hera_analyzer", "templates"), autoescape=select_autoescape(["j2"])
        )
        self.now = now
        self.builder = SupplyReportBuilder(conn)

    def supplies(self, utility: str | None = None, supply: str | None = None) -> list[sqlite3.Row]:
        """Return the supplies with billed consumption.

        Args:
            utility: Only this utility's supplies.
            supply: Only this supply (code or label).

        Returns:
            Rows of v_supplies.
        """
        return self.conn.execute(
            "SELECT s.* FROM v_supplies s"
            " WHERE EXISTS (SELECT 1 FROM daily_usage u WHERE u.supply_id = s.supply_id)"
            "   AND (? IS NULL OR s.utility = ?) AND (? IS NULL OR s.code = ? OR s.label = ?)"
            " ORDER BY CASE s.utility WHEN 'electricity' THEN 1 WHEN 'gas' THEN 2 ELSE 3 END, s.name",
            (utility, utility, supply, supply, supply),
        ).fetchall()

    def reports(self, utility: str | None = None, supply: str | None = None) -> list[SupplyReport]:
        """Return the report of each supply, in tab order (electricity, gas, water).

        A tab is titled by its utility; the supply's name is added when a utility has more
        than one supply.
        """
        rows = self.supplies(utility, supply)
        per_utility: dict[str, int] = {}
        for r in rows:
            per_utility[r["utility"]] = per_utility.get(r["utility"], 0) + 1
        return [
            self.builder.build(
                r,
                UTILITY_TITLE[r["utility"]] + (f" - {r['name']}" if per_utility[r["utility"]] > 1 else ""),
            )
            for r in rows
        ]

    @staticmethod
    def page_data(reports: list[SupplyReport]) -> str:
        """Return the page's data as JSON that is safe inside a <script> element."""
        payload = {
            "baselines": list(BASELINE_CHOICES),
            "supplies": [asdict(r) for r in reports],
        }
        # "<" escaped so that no label or code can close the script element
        return json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c")

    def standalone(self, reports: list[SupplyReport]) -> str:
        """Return the report as one HTML file that needs neither a server nor the internet.

        Args:
            reports: The supplies' reports, at least one.

        Returns:
            The page.
        """
        plotly = resources.files("hera_analyzer").joinpath("static", PLOTLY).read_text(encoding="utf-8")
        return self.env.get_template("report.html.j2").render(
            data_json=self.page_data(reports),
            plotly_js=plotly,
            # the page says which hera wrote it and when (local time), with a link to the project
            version=__version__,
            generated_at=self.now().astimezone().strftime("%Y-%m-%d %H:%M %Z").strip(),
            project_url=PROJECT_URL,
        )

    def write(self, out_dir: Path, utility: str | None = None, supply: str | None = None) -> list[Path]:
        """Write the report page, and remove the pages of older hera versions.

        Args:
            out_dir: The report folder.
            utility: Only this utility's supplies.
            supply: Only this supply (code or label).

        Returns:
            The page written; empty when no supply matches (then nothing is written).
        """
        reports = self.reports(utility, supply)
        if not reports:
            return []
        out_dir.mkdir(parents=True, exist_ok=True)
        self.remove_old_pages(out_dir)
        path = out_dir / PAGE
        path.write_text(self.standalone(reports), encoding="utf-8")
        return [path]

    @staticmethod
    def remove_old_pages(out_dir: Path) -> None:
        """Remove the per-supply pages that hera wrote before 0.10, and their emptied folders.

        Only hera's own page names are removed, from folders whose name looks like hera's
        (utility_name); anything else in the report folder is left alone.
        """
        for folder in out_dir.iterdir():
            if not folder.is_dir() or not re.fullmatch(r"(electricity|gas|water)_[A-Za-z0-9_-]+", folder.name):
                continue
            for name in OLD_PAGES:
                (folder / name).unlink(missing_ok=True)
            if not any(folder.iterdir()):
                folder.rmdir()
