import csv
import json
import re
import subprocess
import sys
from datetime import date

from conftest import flat_bill, legacy_bill, make_pdf

from hera_analyzer.cli import main


def hera(data, *args):
    return main(["--data-dir", str(data.root), *args])


def test_import_list_report_export(data, tmp_path, capsys):
    for i, (start, end) in enumerate([(date(2025, 1, 1), date(2025, 6, 30)), (date(2025, 7, 1), date(2025, 12, 31))]):
        make_pdf(tmp_path / "in" / f"b{i}.pdf", [flat_bill(start, end)])

    assert hera(data, "import", str(tmp_path / "in")) == 0
    out = capsys.readouterr().out
    assert "Imported 2 new PDF(s)" in out
    assert "Checks: 0 error(s), 0 warning(s)" in out

    assert hera(data, "list") == 0
    assert "2025-07-01  2025-12-31" in capsys.readouterr().out

    assert hera(data, "report", "--out", str(tmp_path / "report")) == 0
    page = (tmp_path / "report" / "consumi_settimanali.html").read_text()
    weekly = json.loads(re.search(r"const datiPerAnno = (\{.*?\});", page, re.DOTALL).group(1))
    assert sum(weekly["2025"]["giorni_coperti"]) == 365
    yearly_page = (tmp_path / "report" / "consumi_annuali.html").read_text()
    assert '"anni": [\n    2025\n  ]' in yearly_page

    assert hera(data, "export", "csv", "weekly", "--out", str(tmp_path / "weekly.csv")) == 0
    rows = list(csv.DictReader((tmp_path / "weekly.csv").open()))
    assert len(rows) == 52
    assert sum(float(r["quantity"]) for r in rows) == 3650


def test_check_exit_code_reflects_errors(data, tmp_path):
    make_pdf(tmp_path / "in" / "ok.pdf", [legacy_bill()])
    hera(data, "import", str(tmp_path / "in"))
    assert hera(data, "check") == 0
    (tmp_path / "in2").mkdir()
    (tmp_path / "in2" / "broken.pdf").write_bytes(b"junk")
    hera(data, "import", str(tmp_path / "in2"))
    assert hera(data, "check") == 1


def test_missing_input_path_fails(data, tmp_path, capsys):
    assert hera(data, "import", str(tmp_path / "nope")) == 2
    assert "not a PDF, ZIP or folder" in capsys.readouterr().err


def test_data_dir_from_environment(tmp_path):
    make_pdf(tmp_path / "in" / "a.pdf", [legacy_bill()])
    env_dir = tmp_path / "from-env"
    result = subprocess.run(
        [sys.executable, "-m", "hera_analyzer", "import", str(tmp_path / "in")],
        env={"HERA_DATA_DIR": str(env_dir), "PATH": ""}, capture_output=True, text=True, cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert (env_dir / "hera.db").exists()
    assert len(list((env_dir / "pdfs").rglob("*.pdf"))) == 1
