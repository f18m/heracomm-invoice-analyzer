"""Notifications after a sync run. All data is made up."""

import pytest
from apprise.decorators import notify as apprise_hook

from conftest import POD, legacy_bill, make_pdf
from hera_analyzer.cli import main
from hera_analyzer.cli.server_commands import NotifySettings
from hera_analyzer.jobs import RunState, SyncJob, Trigger
from hera_analyzer.notify import (
    AppriseNotifier,
    Notification,
    NotifyError,
    NotifyEvent,
    NotifyLevel,
    RunNotices,
    parse_events,
    parse_targets,
)

#: Messages received by the heratest:// Apprise target below.
RECEIVED: list[dict[str, str]] = []


@apprise_hook(on="heratest", name="hera test target")
def heratest_target(body, title, notify_type, *args, **kwargs):
    """Receive notifications sent to heratest:// URLs, without any network."""
    RECEIVED.append({"title": title, "body": body, "type": str(notify_type)})
    return "refuse" not in kwargs["meta"]["host"]


class FakeNotifier:
    """Keeps the notifications instead of sending them."""

    def __init__(self, fail=False):
        """Start with none; with fail, refuse every one."""
        self.sent: list[Notification] = []
        self.fail = fail

    def send(self, notification):
        """Keep the notification, or refuse it."""
        if self.fail:
            raise NotifyError("the target could not be reached")
        self.sent.append(notification)

    def events(self):
        """Return the events of the notifications sent."""
        return [n.event for n in self.sent]


@pytest.fixture(autouse=True)
def no_portal(monkeypatch):
    """Remove the portal credentials from the environment."""
    for name in ("HERA_EMAIL", "HERA_PASSWORD", "HERA_PASSWORD_FILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def inbox(tmp_path):
    """Return an empty inbox folder."""
    folder = tmp_path / "inbox"
    folder.mkdir()
    return folder


def test_new_bills_are_notified_once(data, inbox):
    """Notify the bills a run brought in, with their period and cost, and only once."""
    make_pdf(inbox / "a.pdf", [legacy_bill()])
    notifier = FakeNotifier()
    job = SyncJob(data, inbox, notifier=notifier)

    result = job.run(Trigger.SCHEDULE)
    (notification,) = notifier.sent
    assert notification.title == "hera: 1 new bill(s)"
    assert notification.body == "electricity 2025-01-01..2025-02-28: 350 kWh, 143.85 EUR"
    assert notification.level == NotifyLevel.INFO
    assert "notify: bills notification sent" in result.lines

    job.run(Trigger.SCHEDULE)
    assert len(notifier.sent) == 1


def test_supply_codes_never_leave(data, conn, inbox):
    """Name supplies by label in notifications, and never send a POD/PDR or contract code."""
    make_pdf(inbox / "a.pdf", [legacy_bill()])
    job = SyncJob(data, inbox, notifier=(notifier := FakeNotifier()))
    job.run(Trigger.MANUAL)
    with conn:
        conn.execute("UPDATE supplies SET label = 'Casa' WHERE code = ?", (POD,))
    make_pdf(inbox / "b.pdf", [legacy_bill(start="01.03.2025", end="30.04.2025", issued="12.05.2025")])
    job.run(Trigger.MANUAL)
    assert notifier.sent[1].body.startswith("electricity Casa 2025-03-01..2025-04-30")
    assert not any(POD in n.body or POD in n.title for n in notifier.sent)


def test_check_findings_are_masked(conn, data, inbox):
    """Replace supply codes in check findings by the label, or else the utility."""
    make_pdf(inbox / "a.pdf", [legacy_bill()])
    SyncJob(data, inbox).run(Trigger.MANUAL)
    notices = RunNotices(conn)
    assert notices.mask(f"electricity {POD}: no bill covers") == "electricity (electricity supply): no bill covers"
    with conn:
        conn.execute("UPDATE supplies SET label = 'Casa' WHERE code = ?", (POD,))
    assert notices.mask(f"electricity {POD}: no bill covers") == "electricity Casa: no bill covers"


def test_failed_run_is_notified(data, tmp_path):
    """Notify a failed run with what went wrong."""
    notifier = FakeNotifier()
    result = SyncJob(data, tmp_path / "missing", notifier=notifier).run(Trigger.SCHEDULE)
    assert result.state == RunState.FAILED
    (notification,) = notifier.sent
    assert (notification.event, notification.level) == (NotifyEvent.FAILURE, NotifyLevel.FAILURE)
    assert "is not a folder" in notification.body


def test_only_new_check_errors_are_notified(data, inbox):
    """Notify a check error when it first appears, not at every run after."""
    (inbox / "broken.pdf").write_bytes(b"not a pdf")
    notifier = FakeNotifier()
    job = SyncJob(data, inbox, notifier=notifier)
    job.run(Trigger.SCHEDULE)
    errors = [n for n in notifier.sent if n.event == NotifyEvent.ERRORS]
    assert len(errors) == 1 and "[parse_failed]" in errors[0].body
    assert errors[0].title == "hera: 3 new check error(s)"  # one per parser (electricity, gas, water)

    job.run(Trigger.SCHEDULE)
    assert [n.event for n in notifier.sent].count(NotifyEvent.ERRORS) == 1


def test_events_can_be_chosen(data, inbox, tmp_path):
    """Send only the events asked for."""
    make_pdf(inbox / "a.pdf", [legacy_bill()])
    notifier = FakeNotifier()
    SyncJob(data, inbox, notifier=notifier, notify_on=frozenset({NotifyEvent.FAILURE})).run(Trigger.MANUAL)
    assert notifier.sent == []
    SyncJob(data, tmp_path / "missing", notifier=notifier, notify_on=frozenset({NotifyEvent.FAILURE})).run(
        Trigger.MANUAL
    )
    assert notifier.events() == [NotifyEvent.FAILURE]


def test_a_notification_that_fails_does_not_fail_the_run(data, conn, inbox):
    """Record a notification that could not be sent in the run, which still succeeds."""
    make_pdf(inbox / "a.pdf", [legacy_bill()])
    result = SyncJob(data, inbox, notifier=FakeNotifier(fail=True)).run(Trigger.MANUAL)
    assert result.state == RunState.OK
    assert "notify: bills notification not sent: the target could not be reached" in result.lines
    message = conn.execute("SELECT message FROM sync_runs").fetchone()[0]
    assert "notification not sent" in message


def test_apprise_targets():
    """Send through Apprise to every target, and report a target that refuses."""
    RECEIVED.clear()
    notifier = AppriseNotifier(["heratest://one", "heratest://two"])
    assert len(notifier) == 2
    notifier.send(Notification(NotifyEvent.FAILURE, "hera: sync failed", "details", NotifyLevel.FAILURE))
    assert [(m["title"], m["body"], m["type"]) for m in RECEIVED] == [("hera: sync failed", "details", "failure")] * 2
    with pytest.raises(NotifyError, match="refused"):
        AppriseNotifier(["heratest://refuse"]).send(
            Notification(NotifyEvent.BILLS, "t", "b", NotifyLevel.INFO),
        )


def test_an_unknown_target_is_refused_without_showing_it():
    """Refuse a URL Apprise does not know, without echoing it (it may hold a token)."""
    with pytest.raises(NotifyError) as error:
        AppriseNotifier(["heratest://one", "nosuchservice://secret-token"])
    assert "target 2" in str(error.value) and "secret-token" not in str(error.value)
    with pytest.raises(NotifyError, match="no notification target"):
        AppriseNotifier([])


def test_parse_targets_and_events():
    """Read targets one per line or space-separated, and the events as a comma list."""
    text = "# my phone\nntfy://hera-topic\n\ntgram://bot/chat slack://a/b/c/#bills\n"
    assert parse_targets(text) == ["ntfy://hera-topic", "tgram://bot/chat", "slack://a/b/c/#bills"]
    assert parse_events(" failure, bills ") == {NotifyEvent.FAILURE, NotifyEvent.BILLS}
    with pytest.raises(ValueError, match="HERA_NOTIFY_ON"):
        parse_events("failure,typo")


def test_settings_from_the_environment(tmp_path):
    """Read the targets from HERA_NOTIFY_FILE first, else HERA_NOTIFY; all events by default."""
    secret = tmp_path / "notify"
    secret.write_text("heratest://file\n")
    settings = NotifySettings.from_environ({"HERA_NOTIFY_FILE": str(secret), "HERA_NOTIFY": "heratest://env"})
    assert settings.targets == ("heratest://file",)
    assert settings.events == frozenset(NotifyEvent)
    assert "heratest" not in repr(settings)
    assert NotifySettings.from_environ({}).notifier() is None
    assert NotifySettings.from_environ({"HERA_NOTIFY_ON": "errors"}).events == {NotifyEvent.ERRORS}


def test_notify_test_command(monkeypatch, data, capsys):
    """Send a test notification with `hera notify-test`, or say what is missing."""
    RECEIVED.clear()
    monkeypatch.delenv("HERA_NOTIFY_FILE", raising=False)
    monkeypatch.setenv("HERA_NOTIFY", "heratest://phone")
    assert main(["--data-dir", str(data.root), "notify-test"]) == 0
    assert RECEIVED[0]["title"] == "hera: test notification"
    assert "Test notification sent to 1 target(s)." in capsys.readouterr().out

    monkeypatch.setenv("HERA_NOTIFY", "heratest://refuse")
    assert main(["--data-dir", str(data.root), "notify-test"]) == 1
    monkeypatch.delenv("HERA_NOTIFY")
    assert main(["--data-dir", str(data.root), "notify-test"]) == 2
    assert "no notification target" in capsys.readouterr().err
