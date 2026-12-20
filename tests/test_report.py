"""The HTML report pages. All data is made up."""

from datetime import UTC, datetime

from conftest import import_bills, legacy_bill
from hera_analyzer import PROJECT_URL, __version__
from hera_analyzer.analysis import DailyUsage
from hera_analyzer.report import WEEKLY_PAGE, YEARLY_PAGE, ReportWriter


def test_every_page_says_what_wrote_it_and_when(conn, data, tmp_path):
    """Show hera's version, the time the page was written and a link to the project."""
    import_bills(conn, data, tmp_path, [legacy_bill()])
    DailyUsage(conn).rebuild()
    written_at = datetime(2026, 12, 20, 9, 5, tzinfo=UTC)
    written = ReportWriter(conn, now=lambda: written_at).write(tmp_path / "report")
    local = written_at.astimezone().strftime("%Y-%m-%d %H:%M")  # the page shows the server's local time

    assert sorted(p.name for p in written) == sorted([WEEKLY_PAGE, YEARLY_PAGE])
    for page in written:
        html = page.read_text(encoding="utf-8")
        assert f'<meta name="generator" content="hera {__version__}">' in html
        assert f"hera</a> {__version__} il {local}" in html
        assert f'href="{PROJECT_URL}"' in html
