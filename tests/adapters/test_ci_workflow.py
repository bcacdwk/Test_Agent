"""The CI workflow (blueprint v2 7.1 "Windows CI", 8.1, 10 Definition of done; WP6.5) and the one gate: the workflow
parses as YAML, runs on macOS and Windows and calls ``uv run b1500 dev gate`` as its one check step, which runs the
whole step list of ``devtools/gate.py`` (every step even after an earlier one failed: ``tests/adapters/test_gate.py``);
no gate step is repeated in the workflow."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

from b1500_test_agent.devtools import gate

ROOT = Path(__file__).resolve().parents[2]
GATE = [  # blueprint v2 10 "Definition of done", in the gate's order (the CI step list until the gate replaced it)
    'uv run pytest -q -m "not hardware and not acceptance and not wall_clock and not rehearsal" -n auto',
    'uv run pytest -q -m "wall_clock and not hardware and not acceptance"',  # alone: nothing shares their CPU
    'uv run pytest -q -m "rehearsal and not hardware and not acceptance"',  # v2.1 WP21.7: the walk, serially
    "uv run ruff check",
    "uv run b1500 dev recipe-check",
    "uv run b1500 dev lint-skills",
    "uv run b1500 dev gen-index --check",
    "uv run b1500 dev coverage --check",  # WP11.2: docs/coverage.md current, no coverage gap
    "uv run b1500 dev sync-harness --check",
    "uv run b1500 dev tool-budget",
    "uv run b1500 manual status",  # manual build --check needs the PDFs, which CI does not have
    "uv run b1500 doctor",  # WP11.4: installation + config/local checks on backend sim (exit 1 on any FAIL)
]
GATE_COMMAND = "uv run b1500 dev gate"


def _job() -> dict:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    (job,) = workflow["jobs"].values()
    return job


def test_the_gate_runs_exactly_the_definition_of_done_in_order() -> None:
    assert [step.command for step in gate.STEPS] == GATE
    assert len({step.name for step in gate.STEPS}) == len(gate.STEPS)


def test_ci_workflow_calls_the_gate_on_macos_and_windows() -> None:
    job = _job()
    assert {"macos-latest", "windows-latest"} <= set(job["strategy"]["matrix"]["os"])
    assert job["strategy"]["fail-fast"] is False and job["env"]["PYTHONUTF8"] == "1"
    assert job["timeout-minutes"] == 50  # the Windows runner needs ~30 min for the parallel tests alone
    uses = [step["uses"] for step in job["steps"] if "uses" in step]
    assert any(u.startswith("astral-sh/setup-uv@") for u in uses)
    runs = [step["run"].strip() for step in job["steps"] if "run" in step]
    assert runs == ["uv sync --frozen", GATE_COMMAND]


def test_ci_workflow_repeats_no_gate_step() -> None:
    """One list: no step of the workflow runs a gate step's command or tool itself (the gate runs them)."""
    texts = [str(step.get("run", "")) for step in _job()["steps"]]
    for text in texts:
        for step in gate.STEPS:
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


def test_the_three_pytest_steps_run_every_gate_test_once() -> None:
    """The parallel step, the wall-clock step and the rehearsal step split the gate's selection ``not hardware and
    not acceptance`` without a gap or an overlap (the wall-clock tests and the bring-up rehearsal run alone, never
    skipped; no test carries both markers)."""
    parallel, alone, rehearsal = (step.command for step in gate.STEPS[:3])
    assert '"not hardware and not acceptance and not wall_clock and not rehearsal"' in parallel
    assert "-n auto" in parallel
    assert '"wall_clock and not hardware and not acceptance"' in alone and "-n" not in alone.split()
    assert '"rehearsal and not hardware and not acceptance"' in rehearsal and "-n" not in rehearsal.split()
    markers = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"wall_clock: asserts a wall-clock bound of the plan' in markers
    assert '"rehearsal: the bring-up rehearsal' in markers
    texts = {path: path.read_text(encoding="utf-8") for path in (ROOT / "tests").rglob("test_*.py")}
    clocked = [path for path, text in texts.items() if "@pytest.mark.wall_clock" in text]
    assert ROOT / "tests" / "integration" / "test_async_runs.py" in clocked  # the 4 h instant run (blueprint v2 4.1)
    marker = re.compile(r"^pytestmark = pytest\.mark\.rehearsal$", re.MULTILINE)
    walks = [path for path, text in texts.items() if marker.search(text)]
    assert sorted(p.relative_to(ROOT).as_posix() for p in walks) == [
        "tests/integration/test_bringup_sequence.py", "tests/visa_loop/test_bringup_sequence_visa.py"]
    assert not set(clocked) & set(walks)


def test_xdist_is_in_the_dev_group() -> None:
    """``-n auto`` needs pytest-xdist in the locked dev group (blueprint v2 9 "Dependencies")."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "pytest-xdist" in pyproject["dependency-groups"]["dev"]
    assert 'name = "pytest-xdist"' in (ROOT / "uv.lock").read_text(encoding="utf-8")
