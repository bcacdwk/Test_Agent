"""The harness profile table (``deploy/harness_versions.py``; v3 plan §3.1, D30-13): one ``HarnessName``, one
``HarnessProfile`` per harness, every per-harness fact that is data read from it.

- ``HarnessName`` is defined once in ``src/`` and the table has exactly its harnesses, in the same order;
- every path a profile names exists as it says: the templates, examples, permission files, skills folders and
  instruction files are committed; the generated configs are gitignored;
- the readers take their facts from the table: ``harness.TARGETS`` and the permission files, ``sync_harness``'s
  folders, the always-loaded files of the skill lint, the installer, ``find_installed`` (the executable) and the
  sign-in commands of ``update``.
"""

from __future__ import annotations

import ast
import subprocess
import typing
from pathlib import Path

import pytest

from b1500_test_agent.deploy import harness, harness_versions, sync_harness
from b1500_test_agent.deploy.harness_versions import HARNESSES, PROFILES, HarnessName, Installed
from b1500_test_agent.devtools.skills import budgets

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "b1500_test_agent"


def test_harness_name_is_defined_once_in_src() -> None:
    found = []
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] \
                if isinstance(node, ast.AnnAssign) else [node.name] if type(node).__name__ == "TypeAlias" else []
            if any(isinstance(t, ast.Name) and t.id == "HarnessName" for t in targets):
                found.append(path.relative_to(ROOT).as_posix())
    assert found == ["src/b1500_test_agent/deploy/harness_versions.py"]


def test_the_table_has_one_profile_per_harness_name() -> None:
    assert tuple(PROFILES) == HARNESSES == typing.get_args(HarnessName)
    for name, profile in PROFILES.items():
        assert profile.name == name and profile.label and profile.executable
        assert profile.install in typing.get_args(harness_versions.InstallMethod)
    assert len({p.executable for p in PROFILES.values()}) == len(PROFILES)
    assert len({p.skills_dir for p in PROFILES.values()}) == len(PROFILES)


@pytest.mark.parametrize("name", HARNESSES)
def test_every_profile_path_exists_as_the_profile_says(name: HarnessName) -> None:
    profile = PROFILES[name]
    committed = (profile.config_template, profile.example_config, profile.permission_file, profile.instruction_file)
    for rel in committed:
        assert (ROOT / rel).is_file(), rel
    assert (ROOT / profile.skills_dir).is_dir()
    ignored = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", profile.generated_config],
                             check=False)
    assert ignored.returncode == 0, f"{profile.generated_config} must be gitignored (machine-specific)"
    assert profile.init_flag == f"--{name}"


def test_the_readers_take_their_facts_from_the_table() -> None:
    for name, profile in PROFILES.items():
        target = harness.TARGETS[name]
        assert (target.name, target.template, target.output, target.example, target.init_flag) == (
            name, profile.config_template, profile.generated_config, profile.example_config, profile.init_flag)
    assert (harness.CODEX_RULES, harness.CLAUDE_SETTINGS) == (PROFILES["codex"].permission_file,
                                                              PROFILES["claude"].permission_file)
    assert set(harness.PERMISSION_CHECKS) == set(HARNESSES)
    assert (sync_harness.SOURCE_DIR, sync_harness.MIRROR_DIR) == (PROFILES["codex"].skills_dir,
                                                                  PROFILES["claude"].skills_dir)
    assert sync_harness.GENERATED_LINE.startswith(f"<!-- GENERATED from {PROFILES['codex'].skills_dir} by ")
    assert budgets.ALWAYS_LOADED_FILES == tuple(p.instruction_file for p in PROFILES.values())


@pytest.mark.parametrize("name", HARNESSES)
def test_install_and_lookup_follow_the_profile(name: HarnessName) -> None:
    profile = PROFILES[name]
    looked: list[str] = []

    def which(program: str) -> str | None:
        looked.append(program)
        return f"/usr/local/bin/{program}"

    found = harness_versions.find_installed(name, which=which, run=lambda argv: (0, "1.2.3"))
    assert looked == [profile.executable] and found is not None and found.version == "1.2.3"
    argv = harness_versions.installer_argv(name, "1.2.3", "TOOL")
    tool = harness_versions.installer_tool(name, None, which)
    if profile.install == "npm":
        assert argv == ["TOOL", "install", "-g", f"{profile.package}@1.2.3"] and tool == "/usr/local/bin/npm"
        assert harness_versions.installer_command(name, "1.2.3").startswith("npm install -g ")
    else:
        assert argv == ["TOOL", "install", "1.2.3"] and tool == f"/usr/local/bin/{profile.executable}"
        assert harness_versions.installer_command(name, "1.2.3") == f"{profile.executable} install 1.2.3"
        mine = Installed(harness=name, executable="/opt/mine", version="1.0.0", raw="1.0.0", method="native")
        assert harness_versions.installer_tool(name, mine, which) == "/opt/mine"
    assert harness_versions.installer_tool(name, None, lambda program: None) is None


def test_update_asks_each_harness_its_own_sign_in_status(tmp_path: Path) -> None:
    from b1500_test_agent.deploy import update

    ran: list[list[str]] = []

    class Context(update.UpdateContext):
        def run(self, argv: list[str], **_kwargs: object) -> update.Output:  # type: ignore[override]
            ran.append(list(argv))
            return update.Output(1, "", "not logged in")

    ctx = Context(repo=tmp_path, environ={}, windows=False, home=tmp_path, interactive=False, ask=lambda _q: False,
                  say=lambda _text: None)
    present = {name: f"/bin/{PROFILES[name].executable}" for name in HARNESSES}
    rec = update._Record(ctx, update.UpdateReport(mode="check"))
    update._signed_in(ctx, rec, present, [])
    assert ran == [[present[n], *PROFILES[n].sign_in_status] for n in HARNESSES]
    assert rec.report.actions == [
        f"{PROFILES[n].label} is not signed in: run `{' '.join([PROFILES[n].executable, *PROFILES[n].sign_in])}`"
        for n in HARNESSES]
