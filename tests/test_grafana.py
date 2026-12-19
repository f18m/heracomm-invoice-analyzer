"""The Grafana setup of compose.yaml: provisioning files and dashboard queries. All data is made up."""

import json
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

from conftest import flat_bill, make_pdf
from hera_analyzer.jobs import SyncJob, Trigger

ROOT = Path(__file__).resolve().parent.parent
PROVISIONING = ROOT / "docker" / "grafana" / "provisioning"
DASHBOARDS = sorted((PROVISIONING / "dashboards").rglob("*.json"))


def queries(dashboard):
    """Yield (where, SQL) for every panel query and variable query of a dashboard."""
    for panel in dashboard["panels"]:
        for target in panel.get("targets", []):
            yield f"panel {panel['title']!r}", target["rawQueryText"]
    for variable in dashboard["templating"]["list"]:
        yield f"variable {variable['name']!r}", variable["query"]  # the plugin takes the SQL itself


def bind(sql, supply_id):
    """Fill in Grafana's variables as Grafana would: the time range in ms, the chosen supply."""
    sql = sql.replace("$__from", "0").replace("$__to", str(4102444800000))  # 2100-01-01
    return re.sub(r"\$\{supply\}", str(supply_id), sql)


@pytest.fixture(scope="module")
def filled(tmp_path_factory):
    """Return a database with two years of made-up electricity bills, synced once."""
    from hera_analyzer.config import DataDir
    from hera_analyzer.db import Database

    root = tmp_path_factory.mktemp("grafana")
    inbox = root / "inbox"
    for year in (2024, 2025):
        for month in range(1, 13, 2):
            end = date(year + (month == 11), 1 if month == 11 else month + 2, 1).toordinal() - 1
            make_pdf(inbox / f"{year}-{month}.pdf", [flat_bill(date(year, month, 1), date.fromordinal(end))])
    data = DataDir(root / "data")
    SyncJob(data, inbox).run(Trigger.MANUAL)
    database = Database.open(data.db_path)
    yield database.conn
    database.conn.close()


def test_provisioning_files_are_in_the_repository():
    """Keep the files compose.yaml mounts out of .gitignore (its grafana/ state folder once hid them)."""
    files = [PROVISIONING / "datasources" / "hera.yaml", PROVISIONING / "dashboards" / "hera.yaml", *DASHBOARDS]
    assert all(path.is_file() for path in files) and DASHBOARDS
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    ignored = subprocess.run(
        ["git", "check-ignore", *[str(path.relative_to(ROOT)) for path in files]],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    assert ignored == ""


def test_dashboards_use_the_provisioned_datasource():
    """Point every panel and variable at the datasource provisioned by compose.yaml."""
    datasource = (PROVISIONING / "datasources" / "hera.yaml").read_text(encoding="utf-8")
    uid = re.search(r"uid: (\S+)", datasource).group(1)
    for path in DASHBOARDS:
        dashboard = json.loads(path.read_text(encoding="utf-8"))
        uids = {p["datasource"]["uid"] for p in dashboard["panels"] if "datasource" in p}
        uids |= {v["datasource"]["uid"] for v in dashboard["templating"]["list"]}
        assert uids == {uid}, path.name


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda p: p.name)
def test_every_query_runs(filled, path):
    """Run every dashboard query on a filled database, so a renamed view or column fails here."""
    supply_id = filled.execute("SELECT supply_id FROM v_supplies").fetchone()[0]
    dashboard = json.loads(path.read_text(encoding="utf-8"))
    for where, sql in queries(dashboard):
        rows = filled.execute(bind(sql, supply_id)).fetchall()
        assert rows or "FROM check_results" in sql, f"{where} returned nothing"  # flat bills: no findings


def test_time_columns_are_unix_seconds(filled):
    """Give the plugin numbers for its time columns: it reads unix seconds, not ISO dates."""
    supply_id = filled.execute("SELECT supply_id FROM v_supplies").fetchone()[0]
    for path in DASHBOARDS:
        for panel in json.loads(path.read_text(encoding="utf-8"))["panels"]:
            for target in panel.get("targets", []):
                if "time" not in target["timeColumns"]:
                    continue
                cursor = filled.execute(bind(target["rawQueryText"], supply_id))
                names = [column[0] for column in cursor.description]
                times = [row[names.index("time")] for row in cursor.fetchall()]
                assert times == sorted(times) and all(isinstance(t, int) for t in times), panel["title"]
                assert date.fromtimestamp(times[0]).year == 2024, panel["title"]
