"""Harness versions: the committed ``config/harness/validated.yaml``, ``--version`` parsing, the one installer per
harness, the ``doctor`` line ``harness versions``, and the acceptance selection that ignores a version bump."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from b1500_test_agent.deploy import doctor, harness_versions
from b1500_test_agent.deploy.harness_versions import Installed
from b1500_test_agent.devtools.acceptance.selection import GLOBAL_TOUCHES, glob_matches
from tests.adapters.stations import write_seed_validated

REPO_ROOT = Path(__file__).resolve().parents[2]


# -- validated.yaml -------------------------------------------------------------------------------------------------


def test_validated_versions_point_to_their_passing_reports() -> None:
    """Each committed entry names a committed PASS report of exactly that version, dated the day it was validated:
    an S1-S18 full-suite report or that version's qualify report. No version is pinned here."""
    validated = harness_versions.load_validated(REPO_ROOT)
    for name in harness_versions.HARNESSES:
        entry = validated.get(name)
        report = REPO_ROOT / entry.report
        assert report.is_file(), entry.report
        head = report.read_text(encoding="utf-8")[:2000]
        stem = f"docs/acceptance/{entry.validated.isoformat()}-{name}-{entry.version}"
        if entry.report == f"{stem}.md":
            assert f"- Harness: `{name}` {entry.version}" in head
            assert "Result: **PASS** (18/18 scenarios meet the threshold)" in head  # the S1-S18 full suite
        else:
            assert entry.report == f"{stem}-qualify.md", entry.report
            assert f"- Harness: `{name}` {entry.version}" in head and "- Result: **PASS**" in head
            assert "- Ladder: T0 PASS → T1 PASS" in head


@pytest.mark.parametrize(("text", "says"), [
    (("codex: {version: 2.2, validated: 2026-11-26, report: r}\n"
      "claude: {version: 2.1.328, validated: 2026-11-26, report: r}\n"),
     "codex.version"),
    (("codex: {version: 0.170.0, install: homebrew, validated: 2026-11-26, report: r}\n"
      "claude: {version: 2.1.328, validated: 2026-11-26, report: r}\n"),
     "codex.install"),
    ("codex: {version: 0.170.0, validated: 2026-11-26, report: r}\n", "claude"),
    ("codex: [unclosed\n", "cannot be read"),
])
def test_an_invalid_file_says_why(tmp_path: Path, text: str, says: str) -> None:
    path = tmp_path / harness_versions.VALIDATED_FILE
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    with pytest.raises(harness_versions.ValidatedError, match=re.escape(says)):
        harness_versions.load_validated(tmp_path)


def test_a_missing_file_says_git_pull(tmp_path: Path) -> None:
    with pytest.raises(harness_versions.ValidatedError, match=r"missing \(git pull\)"):
        harness_versions.load_validated(tmp_path)


def test_a_version_bump_is_not_a_change_every_scenario_depends_on() -> None:
    """``selection.GLOBAL_TOUCHES`` lists the two templates, not ``config/harness/**``."""
    def global_file(path: str) -> bool:
        return any(glob_matches(path, glob) for glob in GLOBAL_TOUCHES)

    assert not global_file("config/harness/validated.yaml")
    assert global_file("config/harness/codex.config.toml") and global_file("config/harness/mcp.json")


# -- versions and installers -------------------------------------------------------------------------------------------


def test_parse_and_order_versions() -> None:
    assert harness_versions.parse_version("codex-cli 0.170.0") == "0.170.0"
    assert harness_versions.parse_version("2.1.328 (Claude Code)") == "2.1.328"
    assert harness_versions.parse_version("codex (development build)") is None
    assert harness_versions.version_key("0.172.0") > harness_versions.version_key("0.170.0")
    assert harness_versions.version_key("2.1.328-beta.1") == (2, 1, 328)


def test_find_installed_reads_the_version() -> None:
    found = harness_versions.find_installed("codex", which=lambda name: "/opt/bin/codex",
                                            run=lambda argv: (0, "codex-cli 0.170.0\n"))
    assert found == Installed(harness="codex", executable="/opt/bin/codex", version="0.170.0",
                              raw="codex-cli 0.170.0")
    assert harness_versions.find_installed("claude", which=lambda name: None, run=lambda argv: (0, "")) is None
    broken = harness_versions.find_installed("claude", which=lambda name: "/x/.local/bin/claude",
                                             run=lambda argv: (1, "error\n"))
    assert broken is not None and broken.version is None


def test_the_one_installer_per_harness() -> None:
    assert harness_versions.installer_argv("codex", "0.170.0", "/usr/bin/npm") == \
        ["/usr/bin/npm", "install", "-g", "@openai/codex@0.170.0"]
    assert harness_versions.installer_argv("claude", "2.1.328", r"C:\Users\lab\.local\bin\claude.exe") == \
        [r"C:\Users\lab\.local\bin\claude.exe", "install", "2.1.328"]
    assert harness_versions.installer_command("codex", "0.170.0") == "npm install -g @openai/codex@0.170.0"
    assert harness_versions.installer_command("claude", "2.1.328") == "claude install 2.1.328"


# -- doctor: harness versions ---------------------------------------------------------------------------------------

PATHS = {"codex": "/opt/homebrew/lib/node_modules/@openai/codex/bin/codex.js",
         "claude": "/Users/lab/.local/share/claude/versions/2.1.328"}


@pytest.fixture(scope="module")
def seed_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A clone with the seed ``validated.yaml`` (Codex 0.170.0, Claude Code 2.1.328), independent of later bumps."""
    repo = tmp_path_factory.mktemp("seed")
    write_seed_validated(repo)
    return repo


def _versions(root: Path, codex: str | None, claude: str | None, *, lab: bool = False,
              paths: dict[str, str] | None = None) -> doctor.DoctorCheck:
    installed = {"codex": codex, "claude": claude}
    where = paths or PATHS
    by_exe = {where[name]: version for name, version in installed.items()}

    def run(argv: list[str]) -> tuple[int | None, str]:
        version = by_exe[argv[0]]
        return (0, f"{version} (x)\n") if version != "garbage" else (0, "development build\n")

    return doctor.check_harness_versions(root, {}, lab=lab, run=run,
                                         which=lambda name: where[name] if installed[name] else None)


def test_doctor_harness_versions_pass_warn_info(seed_repo: Path) -> None:
    passed = _versions(seed_repo, "0.170.0", "2.1.328")
    assert passed.name == "harness versions" and passed.status == "PASS"
    assert passed.detail == "Codex 0.170.0, Claude Code 2.1.328 = config/harness/validated.yaml"
    assert _versions(seed_repo, "0.170.0", None).status == "PASS"  # Claude Code is optional
    older = _versions(seed_repo, "0.169.0", "2.1.328")
    assert older.status == "WARN" and older.detail == (
        "Codex 0.169.0 installed, 0.170.0 validated; Claude Code 2.1.328 = validated: run `uv run b1500 update`")
    newer = _versions(seed_repo, "0.170.0", "2.1.330")
    assert newer.status == "WARN" and newer.detail.endswith(
        "run `uv run b1500 update` or qualify it: `uv run b1500 dev harness qualify`")
    assert "qualify" not in _versions(seed_repo, "0.170.0", "2.1.330", lab=True).detail  # the lab PC never qualifies
    none = _versions(seed_repo, None, None)
    assert none.status == "INFO" and "no harness CLI on PATH" in none.detail and "Codex 0.170.0" in none.detail
    unreadable = _versions(seed_repo, "garbage", "2.1.328")
    assert unreadable.status == "WARN" and "Codex: cannot read its version" in unreadable.detail


def test_doctor_without_the_file_warns(tmp_path: Path) -> None:
    check = doctor.check_harness_versions(tmp_path, {}, lab=False, which=lambda name: None, run=lambda argv: (0, ""))
    assert check.status == "WARN" and "validated.yaml is missing" in check.detail
