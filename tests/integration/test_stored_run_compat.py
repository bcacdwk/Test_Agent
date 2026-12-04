"""The stored-run format pin: ``tests/fixtures/runs/v3/runs/`` holds one simulator ``mosfet.idvg`` run (label
``fixture v3``, DUT instance ``W1-D03``, host and data path anonymised) that this code must list, show, load, analyse
and annotate."""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.analysis.dataset import INDEX_FILE, MANIFEST_FILE, find_run, load_run
from b1500_test_agent.archive.store import RunStore
from b1500_test_agent.fsio import sha256_file
from b1500_test_agent.models.run import RunManifest
from tests.support.world import REPO_ROOT, World

FIXTURES = REPO_ROOT / "tests" / "fixtures" / "runs"
RELEASES = sorted(p.name for p in FIXTURES.iterdir() if p.is_dir())
ROWS = 101
METHOD = "vth_linear_extrapolation"


def index_entry(release: str) -> dict[str, Any]:
    """The one line of the release's ``index.jsonl``."""
    lines = (FIXTURES / release / "runs" / INDEX_FILE).read_bytes().split(b"\n")
    assert lines[-1] == b"" and len(lines) == 2, lines
    entry = json.loads(lines[0])
    assert isinstance(entry, dict)
    return entry


def stored(world: World, release: str) -> dict[str, Any]:
    """Copy the release's archive into the world's data folder; returns its index line."""
    shutil.copytree(FIXTURES / release / "runs", world.runs_dir)
    return index_entry(release)


@pytest.mark.parametrize("release", RELEASES)
def test_the_fixture_is_intact(release: str) -> None:
    """The fixture is what its release wrote, up to the anonymising edits: the manifest validates and lists the sha256
    of every other file of the folder, and the index line names that folder."""
    run_id = index_entry(release)["run_id"]
    folder = find_run(run_id, data_root=FIXTURES / release)
    manifest = RunManifest.model_validate_json((folder / MANIFEST_FILE).read_text(encoding="utf-8"))
    files = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} - {MANIFEST_FILE}
    assert set(manifest.files) == files
    assert all(sha256_file(folder / rel) == digest for rel, digest in manifest.files.items())
    assert manifest.run_id == run_id and manifest.backend == "sim" and manifest.outcome == "completed"
    assert index_entry(release)["path"] == folder.relative_to(FIXTURES / release / "runs").as_posix()


@pytest.mark.parametrize("release", RELEASES)
def test_a_stored_run_lists_shows_loads_analyses_and_annotates(world: World, release: str) -> None:
    line = stored(world, release)
    run_id, label, dut = line["run_id"], line["label"], line["dut_instance"]
    assert label and dut
    service = world.service()

    listed = service.list_runs()
    assert listed.ok and listed.total == 1, listed.message
    entry = listed.runs[0]
    assert (entry.run_id, entry.label, entry.dut_instance, entry.outcome) == (run_id, label, dut, "completed")
    assert entry.backend == "sim" and entry.simulated is True
    assert service.list_runs(recipe_id="mosfet.*", status="completed").total == 1
    latest = RunStore(world.runs_dir).latest("mosfet.idvg")
    assert latest is not None and latest["run_id"] == run_id

    detail = service.get_run(run_id, include=["summary", "quality", "data", "audit", "notes"])
    assert detail.ok and detail.errors == [] and detail.simulated, detail.message
    assert detail.run is not None and detail.run.outcome == "completed" and detail.run.label == label
    assert detail.quality is not None and detail.quality.verdict == "ok"
    assert detail.data is not None and detail.data.rows_total == ROWS and detail.audit

    data = load_run(run_id, data_root=world.data)
    assert len(data.table) == ROWS and data.manifest.table_rows == ROWS
    assert {"step", "trust", "gate_V", "drain_I", "drain_I_status"} <= set(data.table.columns)

    analysed = service.analyze_run(run_id, METHOD)
    assert analysed.ok and "CAUTION" not in analysed.message, analysed.message
    (result,) = analysed.results
    assert result.value is not None and math.isfinite(result.value) and result.unit == "V"
    assert service.analyze_run(run_id, "quality_report").ok

    noted = service.annotate_run(run_id, f"read by this release ({release} archive)", tags=["compat"])
    assert noted.ok and noted.note_id == "note-001", noted.message
    notes = service.get_run(run_id, include=["notes"]).notes
    assert notes is not None and [n.text for n in notes] == [f"read by this release ({release} archive)"]
    written = sorted(p.name for p in (Path(data.path or "") / "analysis").glob("*.json"))
    assert written == ["quality_report-1.json", f"{METHOD}-1.json", f"{METHOD}-2.json"]
