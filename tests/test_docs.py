"""The settings reference, the two compose files and the release bundle stay in step with the code."""

import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CONFIGURATION = ROOT / "docs" / "configuration.md"
README = ROOT / "README.md"


def settings_read_by_the_code():
    """Return the HERA_* environment variables the program reads."""
    pattern = re.compile(r"""(?:environ|env)(?:\.get\(|\[)\s*["'](HERA_[A-Z_]+)["']""")
    return {m for path in (ROOT / "src").rglob("*.py") for m in pattern.findall(path.read_text(encoding="utf-8"))}


def compose_variables(path):
    """Return the ${VARIABLE} names a compose file takes from the environment or .env."""
    return set(re.findall(r"\$\{([A-Z_]+)(?::-[^}]*)?\}", path.read_text(encoding="utf-8")))


def github_anchor(heading):
    """Return the anchor GitHub gives a Markdown heading."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


def anchors(path):
    """Return the anchors of a Markdown file's headings."""
    return {github_anchor(h) for h in re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.M)}


def test_every_setting_is_documented():
    """Document every environment variable the code reads in docs/configuration.md."""
    read = settings_read_by_the_code()
    assert {"HERA_DATA_DIR", "HERA_EMAIL", "HERA_UI_AUTH", "HERA_NOTIFY_ON"} <= read  # the pattern finds them
    text = CONFIGURATION.read_text(encoding="utf-8")
    assert sorted(v for v in read if f"`{v}`" not in text) == []


def test_every_compose_variable_is_in_example_env_and_documented():
    """Offer every variable of compose.yaml in example.env, and document it."""
    variables = compose_variables(ROOT / "compose.yaml")
    assert {"HERA_EMAIL", "HERA_UID", "HERA_UI_PORT"} <= variables
    example = {line.split("=", 1)[0] for line in (ROOT / "example.env").read_text().splitlines() if "=" in line}
    text = CONFIGURATION.read_text(encoding="utf-8")
    assert sorted(variables - example) == []
    assert sorted(v for v in variables if f"`{v}`" not in text) == []


def test_user_compose_pulls_and_dev_compose_builds():
    """Pull the published image in compose.yaml; build from the checkout in compose.dev.yaml only."""
    user = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    dev = (ROOT / "compose.dev.yaml").read_text(encoding="utf-8")
    assert not re.search(r"^\s*build:", user, re.M)
    assert "image: ghcr.io/f18m/heracomm-invoice-analyzer:latest" in user
    assert re.search(r"^\s*build: \.$", dev, re.M)
    assert "127.0.0.1:8080:8080" in dev and 'HERA_UI_AUTH: "off"' in dev
    # the user compose may only mount files the release bundle ships (and the folders users make)
    mounted = set(re.findall(r"^\s*- \./([^:]+):", user, re.M))
    assert mounted == {"data", "inbox", "grafana", "docker/grafana/provisioning"}


@pytest.mark.parametrize(("source", "target"), [(README, README), (README, CONFIGURATION)])
def test_links_to_headings_exist(source, target):
    """Point every link to a heading at a heading that exists."""
    text = source.read_text(encoding="utf-8")
    if target == source:
        links = re.findall(r"\]\(#([^)]+)\)", text)
    else:
        links = re.findall(rf"\]\({re.escape(target.relative_to(ROOT).as_posix())}#([^)]+)\)", text)
    assert links
    assert sorted(set(links) - anchors(target)) == []


@pytest.mark.skipif(shutil.which("make") is None or shutil.which("tar") is None, reason="needs make and tar")
def test_release_bundle_has_what_a_compose_user_needs(tmp_path):
    """Pack compose.yaml with the image pinned, example.env, the Grafana provisioning and the docs."""
    subprocess.run(
        ["make", "-s", "compose-bundle", "VERSION=9.8.7", f"DIST={tmp_path}"], cwd=ROOT, check=True, capture_output=True
    )
    with tarfile.open(tmp_path / "hera-compose.tar.gz") as bundle:
        names = {n.removeprefix("./") for n in bundle.getnames()}
        compose = bundle.extractfile("compose.yaml").read().decode()
    assert {
        "compose.yaml",
        "example.env",
        "docs/configuration.md",
        "docker/grafana/provisioning/datasources/hera.yaml",
        "docker/grafana/provisioning/dashboards/hera/hera.json",
    } <= names
    assert not any(n.startswith(".env") or "secrets" in n for n in names)
    assert "image: ghcr.io/f18m/heracomm-invoice-analyzer:9.8.7" in compose
    assert "heracomm-invoice-analyzer:latest" not in compose
