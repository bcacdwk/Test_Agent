"""The CI workflow runs the gate as its one check step on macOS and Windows; the guards that keep a test from dropping
out of both tiers (``tests/core.txt`` entries, the ``full`` marker, the serial full-tier steps, the Windows core)."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from b1500_test_agent.devtools import gate

ROOT = Path(__file__).resolve().parents[2]
GATE_COMMAND = "uv run b1500 dev gate --tier ${{ matrix.tier }}"
REQUIRED_CHECKS = {"lint-skills", "recipe-check", "gen-index", "sync-harness"}
"""Checks that stand in for test files of their own: the full tier must keep them."""


def _job() -> dict:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    (job,) = workflow["jobs"].values()
    return job


def _test_texts() -> dict[str, str]:
    return {path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in (ROOT / "tests").rglob("test_*.py")}


def test_the_workflow_runs_the_gate_once_per_os_and_no_gate_step_itself() -> None:
    job = _job()
    assert {"macos-latest", "windows-latest"} <= set(job["strategy"]["matrix"]["os"])
    runs = [step["run"].strip() for step in job["steps"] if "run" in step]
    assert runs == ["uv sync --frozen", GATE_COMMAND]
    for text in runs:
        words = text.split()
        assert "pytest" not in words and "ruff" not in words, text
        assert re.search(r"\bb1500\b", text) is None or text == GATE_COMMAND, text


def test_each_tier_has_unique_steps_and_the_full_tier_every_check() -> None:
    full = gate.steps("full", ROOT)
    for system in gate.CORE_SYSTEMS:
        core = gate.steps("core", ROOT, system)
        assert core[:-1] == gate.CORE_CHECKS and core[-1].argv[-core[-1].listed:] == gate.core_entries(ROOT, system)
    for steps in (core, full):
        assert len({step.name for step in steps}) == len(steps) == len({step.argv for step in steps})
    assert full == (*gate.CHECKS, *gate.FULL_TESTS) and gate.CHECKS[:len(gate.CORE_CHECKS)] == gate.CORE_CHECKS
    assert REQUIRED_CHECKS <= {step.name for step in gate.CHECKS}


def test_the_three_full_test_steps_run_every_gate_test_once() -> None:
    """The parallel, wall-clock and rehearsal steps split ``not hardware and not acceptance`` without a gap or an
    overlap; the serial steps collect only their files, which must equal the files carrying the marker (the needles
    are built so this file does not match them)."""
    parallel, alone, rehearsal = (step.argv for step in gate.FULL_TESTS)
    assert "not hardware and not acceptance and not wall_clock and not rehearsal" in parallel
    assert "-n" in parallel and not any(word.startswith("tests/") for word in parallel)
    assert "wall_clock and not hardware and not acceptance" in alone and "-n" not in alone
    assert "rehearsal and not hardware and not acceptance" in rehearsal and "-n" not in rehearsal
    texts = _test_texts()
    clocked = sorted(path for path, text in texts.items() if "mark." + "wall_clock" in text)
    walks = sorted(path for path, text in texts.items() if "mark." + "rehearsal" in text)
    assert list(gate.WALL_CLOCK_FILES) == clocked and alone[-len(clocked):] == tuple(clocked)
    assert list(gate.REHEARSAL_FILES) == walks and rehearsal[-len(walks):] == tuple(walks)
    marker = re.compile(r"^pytestmark = pytest\.mark\.rehearsal$", re.MULTILINE)
    assert all(marker.search(texts[path]) for path in walks)  # the whole file is the walk
    assert not set(clocked) & set(walks)


def test_the_core_list_names_existing_tests_once_and_the_full_marker_only_listed_files() -> None:
    """Every entry is unique and exists, no node id sits in a file listed whole, and every file whose tests carry
    the ``full`` marker is listed whole (elsewhere the marker would mean nothing); only the core filters on it."""
    entries = gate.core_entries(ROOT, "macos")  # both parts
    assert entries and len(entries) == len(set(entries))
    whole = {entry for entry in entries if "::" not in entry}
    for entry in entries:
        assert (ROOT / entry.split("::")[0]).exists(), entry
        assert "::" not in entry or entry.split("::")[0] not in whole, entry
    marked = sorted(path for path, text in _test_texts().items() if "@pytest.mark." + "full" in text)
    assert marked, "no slow test of a core file is marked full"
    for path in marked:
        assert path in whole or any(path.startswith(f"{folder.rstrip('/')}/") for folder in whole), path
    assert gate.CORE_SELECTION == f"{gate.GATE_SELECTION} and not full"
    assert not any("full" in word.split() for step in gate.FULL_TESTS for word in step.argv)


def test_no_core_file_below_the_macos_line_branches_on_the_os() -> None:
    """The Windows core runs the entries above ``[macos]``, so a listed file that branches on the OS sits there."""
    every, macos_only = gate.core_parts(ROOT)
    assert every and macos_only and not set(every) & set(macos_only)
    branches = re.compile("|".join(re.escape(n) for n in ("sys." + "platform", "os." + "name", "_WIN" + "DOWS",
                                                         '"win' + '32"')))
    for entry in macos_only:
        path = ROOT / entry.split("::")[0]
        for file in sorted(path.rglob("test_*.py")) if path.is_dir() else [path]:
            assert not branches.search(file.read_text(encoding="utf-8")), f"{entry} branches on the OS: list it " \
                                                                         "above [macos]"
