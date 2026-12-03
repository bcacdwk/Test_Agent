"""The CI workflow and the gate's two tiers (owner decision OD30-11): the workflow parses as YAML, runs on macOS and
Windows and calls ``uv run b1500 dev gate --tier <tier>`` as its one check step, core on a branch push or pull
request and full on a release tag or a manual run; a newer push cancels only a superseded push or pull-request run.
The step lists of both tiers are pinned here (they live once, in ``devtools/gate.py``; every step runs even after an
earlier one failed: ``tests/adapters/test_gate.py``), with the guards that keep a test from dropping out of both tiers:
``tests/core.txt`` names existing files once, the ``full`` marker sits only in files it lists whole, and the serial
steps collect exactly the files that carry their marker; the Windows core is the list's every-OS part, which holds every
listed file that branches on the OS (owner, 2026-12-03: Windows, the lab OS, first)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

from b1500_test_agent.devtools import gate

ROOT = Path(__file__).resolve().parents[2]
CHECKS_CORE = [
    "uv run ruff check",
    "uv run b1500 dev recipe-check",
    "uv run b1500 dev gen-index --check",
    "uv run b1500 dev coverage --check",  # docs/coverage.md current, no coverage gap
    "uv run b1500 dev sync-harness --check",
]


def gate_core(system: gate.CoreSystem) -> list[str]:
    """The core tier's step commands on ``system``: the same checks, the tests of that OS's part of the list."""
    return [*CHECKS_CORE, ('uv run pytest -q -n auto -m "not hardware and not acceptance and not full" --durations=10 '
                           f"<tests/core.txt, {system}: {len(gate.core_entries(ROOT, system))} entries>")]


GATE_FULL = [
    *CHECKS_CORE,
    "uv run b1500 dev lint-skills",
    "uv run b1500 dev tool-budget",
    "uv run b1500 manual status",  # manual build --check needs the PDFs, which CI does not have
    "uv run b1500 doctor",  # installation + config/local checks on backend sim (exit 1 on any FAIL)
    'uv run pytest -q -n auto -m "not hardware and not acceptance and not wall_clock and not rehearsal" --durations=25',
    'uv run pytest -q -m "wall_clock and not hardware and not acceptance" ' + " ".join(gate.WALL_CLOCK_FILES),
    'uv run pytest -q -m "rehearsal and not hardware and not acceptance" ' + " ".join(gate.REHEARSAL_FILES),
]
FULL_WHEN = "(github.event_name == 'workflow_dispatch' || startsWith(github.ref, 'refs/tags/'))"
"""The one condition of a full run: a manual run or a pushed tag (only ``v*`` tags start a run)."""
GATE_COMMAND = "uv run b1500 dev gate --tier ${{ matrix.tier }}"


def _workflow() -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))


def _job() -> dict:
    (job,) = _workflow()["jobs"].values()
    return job


def _test_texts() -> dict[str, str]:
    return {path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in (ROOT / "tests").rglob("test_*.py")}


def test_each_tier_runs_exactly_its_steps_in_order() -> None:
    """Core: the five quick checks, then the listed tests; full: every check first (a failing check shows within
    seconds), then the three test steps."""
    full = gate.steps("full", ROOT)
    assert [step.command for step in full] == GATE_FULL
    for system in gate.CORE_SYSTEMS:
        core = gate.steps("core", ROOT, system)
        assert [step.command for step in core] == gate_core(system)
        assert core[-1].argv[-core[-1].listed:] == gate.core_entries(ROOT, system)  # the entries go to pytest
    for steps in (core, full):
        assert len({step.name for step in steps}) == len(steps)
    assert gate.CHECKS[:len(gate.CORE_CHECKS)] == gate.CORE_CHECKS


def test_the_workflow_runs_core_on_a_push_and_full_on_a_tag_or_a_manual_run() -> None:
    workflow = _workflow()
    triggers = workflow.get("on", workflow.get(True))  # YAML 1.1 reads the key `on` as true
    assert triggers == {"push": {"branches": ["**"], "tags": ["v*"]}, "pull_request": None,
                        "workflow_dispatch": None}
    job = _job()
    assert job["strategy"]["matrix"]["tier"] == [f"${{{{ {FULL_WHEN} && 'full' || 'core' }}}}"]
    assert job["timeout-minutes"] == "${{ matrix.tier == 'full' && 60 || 5 }}"  # owner: full < 1 h; core ~100 s
    assert job["name"] == "gate ${{ matrix.tier }} (${{ matrix.os }})"


def test_a_newer_push_cancels_only_a_superseded_push_or_pull_request_run() -> None:
    """A push or pull-request run is grouped by its ref, so the next push to that ref cancels it; a tag push or a
    manual run is grouped by its own run id, so nothing cancels or replaces it."""
    concurrency = _workflow()["concurrency"]
    assert concurrency == {"group": f"ci-${{{{ {FULL_WHEN} && github.run_id || github.ref }}}}",
                           "cancel-in-progress": True}


def test_ci_workflow_calls_the_gate_on_macos_and_windows() -> None:
    job = _job()
    assert {"macos-latest", "windows-latest"} <= set(job["strategy"]["matrix"]["os"])
    assert job["strategy"]["fail-fast"] is False and job["env"]["PYTHONUTF8"] == "1"
    uses = [step["uses"] for step in job["steps"] if "uses" in step]
    assert any(u.startswith("astral-sh/setup-uv@") for u in uses)
    runs = [step["run"].strip() for step in job["steps"] if "run" in step]
    assert runs == ["uv sync --frozen", GATE_COMMAND]


def test_ci_workflow_repeats_no_gate_step() -> None:
    """One list: no step of the workflow runs a gate step's command or tool itself (the gate runs them)."""
    texts = [str(step.get("run", "")) for step in _job()["steps"]]
    for text in texts:
        for step in gate.steps("full", ROOT):
            assert step.command not in text, (step.name, text)
        words = text.split()
        assert "pytest" not in words and "ruff" not in words, text
        assert re.search(r"\bb1500\b", text) is None or text.strip() == GATE_COMMAND, text


def test_the_python_version_has_one_home() -> None:
    """``.python-version`` names the development and CI Python (D30-21), inside ``requires-python``; the workflow does
    not pin one of its own, ``doctor`` reads the bounds from ``pyproject.toml``."""
    from b1500_test_agent.deploy.doctor import python_allowed

    version = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    assert version == "3.12"
    spec = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["requires-python"]
    assert python_allowed(spec, tuple(int(part) for part in version.split("."))) is True
    for step in _job()["steps"]:
        assert "python-version" not in (step.get("with") or {}), step


def test_the_three_full_test_steps_run_every_gate_test_once() -> None:
    """The parallel step, the wall-clock step and the rehearsal step split the gate's selection ``not hardware and
    not acceptance`` without a gap or an overlap (the wall-clock tests and the bring-up rehearsal run alone, never
    skipped; no test carries both markers). The two serial steps collect only their own files, so those lists must
    equal the files that carry the marker (the needles are built so this file does not match them)."""
    parallel, alone, rehearsal = (step.argv for step in gate.FULL_TESTS)
    assert "not hardware and not acceptance and not wall_clock and not rehearsal" in parallel
    assert "-n" in parallel and "auto" in parallel and not any(word.startswith("tests/") for word in parallel)
    assert "wall_clock and not hardware and not acceptance" in alone and "-n" not in alone
    assert "rehearsal and not hardware and not acceptance" in rehearsal and "-n" not in rehearsal
    markers = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"wall_clock: asserts a wall-clock bound of the plan' in markers
    assert '"rehearsal: the bring-up rehearsal' in markers
    texts = _test_texts()
    clocked = sorted(path for path, text in texts.items() if "mark." + "wall_clock" in text)
    walks = sorted(path for path, text in texts.items() if "mark." + "rehearsal" in text)
    assert "tests/integration/test_async_runs.py" in clocked  # the 4 h instant run (blueprint v2 4.1)
    assert list(gate.WALL_CLOCK_FILES) == clocked and alone[-len(clocked):] == tuple(clocked)
    assert list(gate.REHEARSAL_FILES) == walks and rehearsal[-len(walks):] == tuple(walks)
    marker = re.compile(r"^pytestmark = pytest\.mark\.rehearsal$", re.MULTILINE)
    assert all(marker.search(texts[path]) for path in walks)  # the whole file is the walk
    assert not set(clocked) & set(walks)


def test_the_core_list_names_existing_tests_once_and_the_full_marker_only_listed_files() -> None:
    """``tests/core.txt``: every entry is unique and its file exists (a stale node id also fails the core step: pytest
    exits 4), no node id sits in a file that is also listed whole; every file whose tests carry the ``full`` marker is
    listed whole (the marker only narrows the core, so elsewhere it would mean nothing). The core marker selection is
    the gate's selection minus ``full``, and the full tier never filters on ``full``."""
    entries = gate.core_entries(ROOT, "macos")  # both parts
    assert len(entries) == len(set(entries)) and entries
    files = [entry.split("::")[0] for entry in entries]
    for path in files:
        assert (ROOT / path).exists(), path
    whole = {entry for entry in entries if "::" not in entry}
    for entry in entries:
        assert "::" not in entry or entry.split("::")[0] not in whole, entry
    marked = sorted(path for path, text in _test_texts().items() if "@pytest.mark." + "full" in text)
    assert marked, "no slow test of a core file is marked full"
    for path in marked:
        assert path in whole or any(path.startswith(f"{folder.rstrip('/')}/") for folder in whole), path
    assert gate.CORE_SELECTION == f"{gate.GATE_SELECTION} and not full"
    assert '"full: a slow test inside a file that tests/core.txt lists' in \
        (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert not any("full" in word.split() for step in gate.FULL_TESTS for word in step.argv)


def test_xdist_is_in_the_dev_group() -> None:
    """``-n auto`` needs pytest-xdist in the locked dev group (blueprint v2 9 "Dependencies")."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "pytest-xdist" in pyproject["dependency-groups"]["dev"]
    assert 'name = "pytest-xdist"' in (ROOT / "uv.lock").read_text(encoding="utf-8")


def test_the_windows_core_is_the_every_os_part_and_holds_every_os_dependent_core_file() -> None:
    """The Windows core runs the entries above ``[macos]``; the macOS core runs those and the rest. A listed test file
    that branches on the OS never sits in the macOS-only part, and the OS-dependent groups the owner's rule names keep
    their files in the Windows core (files and retries, processes and console, the WGFMU binding, the hook, the
    instrument transports, the CLI). The needles are built so this file does not match them."""
    every, macos_only = gate.core_parts(ROOT)
    assert gate.core_entries(ROOT, "windows") == every and gate.core_entries(ROOT, "macos") == every + macos_only
    assert every and macos_only and not set(every) & set(macos_only)
    branches = re.compile("|".join(re.escape(n) for n in ("sys." + "platform", "os." + "name", "_WIN" + "DOWS",
                                                         '"win' + '32"')))
    for entry in macos_only:
        path = ROOT / entry.split("::")[0]
        for file in sorted(path.rglob("test_*.py")) if path.is_dir() else [path]:
            text = file.read_text(encoding="utf-8")
            assert not branches.search(text), f"{entry} branches on the OS: list it above [macos]"
    for essential in ("tests/unit/test_fsio.py", "tests/unit/test_windows_shared_reads.py", "tests/unit/test_paths.py",
                      "tests/adapters/test_subprocess_utf8.py", "tests/adapters/test_windows_readiness.py",
                      "tests/wgfmu_abi", "tests/adapters/test_guard_hook.py", "tests/visa_loop/test_transport.py",
                      "tests/safety/test_fail_closed_exit.py"):
        assert essential in every, essential
    assert any(entry.startswith("tests/adapters/test_cli_commands.py::") for entry in every)
