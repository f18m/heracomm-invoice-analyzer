"""The `hera` command line, end to end. All data is made up."""

import csv
import json
import re
import subprocess
import sys
from datetime import date

from conftest import POD, flat_bill, gas_bill, legacy_bill, make_pdf
from hera_analyzer.cli import main


def hera(data, *args):
    """Run `hera` on the test's data folder and return its exit code."""
    return main(["--data-dir", str(data.root), *args])


def report_supplies(folder):
    """Return the supplies of the report page written in this folder."""
    html = (folder / "index.html").read_text()
    return json.loads(re.search(r'type="application/json">(.*?)</script>', html, re.DOTALL).group(1))["supplies"]


def test_import_list_report_export(data, tmp_path, capsys):
    """Import, list, report and export through the command line."""
    for i, (start, end) in enumerate([(date(2025, 1, 1), date(2025, 6, 30)), (date(2025, 7, 1), date(2025, 12, 31))]):
        make_pdf(tmp_path / "in" / f"b{i}.pdf", [flat_bill(start, end)])

    assert hera(data, "import", str(tmp_path / "in")) == 0
    out = capsys.readouterr().out
    assert "Imported 2 new PDF(s)" in out
    assert "Checks: 0 error(s), 0 warning(s)" in out

    assert hera(data, "list") == 0
    assert f"{POD}  2025-07-01  2025-12-31" in capsys.readouterr().out

    assert hera(data, "report", "--out", str(tmp_path / "report")) == 0
    (supply,) = report_supplies(tmp_path / "report")
    assert sum(supply["years"]["2025"]["days"]) == 365
    assert (supply["name"], supply["unit"]) == (POD, "kWh")
    assert [t["year"] for t in supply["totals"]] == [2025]

    assert hera(data, "export", "csv", "weekly", "--out", str(tmp_path / "weekly.csv")) == 0
    rows = list(csv.DictReader((tmp_path / "weekly.csv").open()))
    assert len(rows) == 52
    assert sum(float(r["quantity"]) for r in rows) == 3650


def test_check_exit_code_reflects_errors(data, tmp_path):
    """Exit `hera check` with 1 when a check finds an error."""
    make_pdf(tmp_path / "in" / "ok.pdf", [legacy_bill()])
    hera(data, "import", str(tmp_path / "in"))
    assert hera(data, "check") == 0
    (tmp_path / "in2").mkdir()
    (tmp_path / "in2" / "broken.pdf").write_bytes(b"junk")
    hera(data, "import", str(tmp_path / "in2"))
    assert hera(data, "check") == 1


def test_missing_input_path_fails(data, tmp_path, capsys):
    """Fail with exit code 2 on an import path that does not exist."""
    assert hera(data, "import", str(tmp_path / "nope")) == 2
    assert "not a PDF, ZIP or folder" in capsys.readouterr().err


def test_data_dir_from_environment(tmp_path):
    """Take the data folder from HERA_DATA_DIR."""
    make_pdf(tmp_path / "in" / "a.pdf", [legacy_bill()])
    env_dir = tmp_path / "from-env"
    result = subprocess.run(
        [sys.executable, "-m", "hera_analyzer", "import", str(tmp_path / "in")],
        env={"HERA_DATA_DIR": str(env_dir), "PATH": ""},
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert (env_dir / "hera.db").exists()
    assert len(list((env_dir / "pdfs").rglob("*.pdf"))) == 1


def test_supplies_label_report_and_stdout_export(data, tmp_path, capsys, monkeypatch):
    """Label a supply, report on it and export a view to standard output."""
    monkeypatch.chdir(tmp_path)
    make_pdf(tmp_path / "in" / "a.pdf", [legacy_bill(), gas_bill()])
    hera(data, "import", str(tmp_path / "in"))
    capsys.readouterr()

    assert hera(data, "supplies") == 0
    out = capsys.readouterr().out
    assert POD in out and "00000000000001" in out

    assert hera(data, "supplies", "label", POD, "Casa <mare>") == 0
    assert "Casa <mare>" in capsys.readouterr().out
    assert hera(data, "supplies", "label", "nope", "x") == 2

    assert hera(data, "report", "--utility", "gas", "--out", str(tmp_path / "r")) == 0
    assert [(s["utility"], s["unit"]) for s in report_supplies(tmp_path / "r")] == [("gas", "Smc")]
    assert hera(data, "report", "--supply", "Casa <mare>", "--out", str(tmp_path / "r2")) == 0
    (supply,) = report_supplies(tmp_path / "r2")
    assert supply["name"] == "Casa <mare>"
    assert "Casa <mare>" not in (tmp_path / "r2" / "index.html").read_text()  # escaped in the page

    capsys.readouterr()
    assert hera(data, "export", "csv", "supplies", "--out", "-") == 0
    rows = list(csv.DictReader(capsys.readouterr().out.splitlines()))
    assert {(r["utility"], r["name"]) for r in rows} == {("electricity", "Casa <mare>"), ("gas", "00000000000001")}
    assert not (tmp_path / "-").exists()
