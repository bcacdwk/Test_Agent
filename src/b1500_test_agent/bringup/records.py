"""Lab bring-up helpers (blueprint v2 2.1, 7.2, 7.4), all agent ok: ``capture`` (``b1500 bringup capture
RUN_ID…|probe``) and ``record`` (``record STAGE --run H…``); ``propose_station`` and ``bringup_status`` are in
``station.py``.

Imports only ``service``, ``models`` and the modules after it in the package's chain, ``steps`` and ``ledger``
(layering test; they never import this module): archived runs and probe records are read through
``service/evidence.py``. Nothing here writes ``config/local/`` or ``validation/hw/``: fixtures and draft records go to
``work/bringup/``; only a human reviewer moves a draft record to ``validation/hw/``.

**Capture** (``capture``): the instrument answers of hardware runs (``H…``, backend visa, run files unchanged since
the run) or of a hardware probe record become anonymized golden fixtures in the ``tests/fixtures/flex/`` format
(``tests/support/flex_fixtures.py``) under ``work/bringup/fixtures/<run id or probe stem>/<kind>_<nn>.txt``: one file
per distinct answer, the ``*IDN?`` serial replaced by ``0``, ``expect`` from the driver's parsers, ``source`` naming the
capture and the manual page of the format (``FORMAT_PAGES``: the Programming Guide, the WGFMU guide for the library
strings); answers the parser rejects go to ``unparsed/`` with the parser's message; a multi-line or empty answer
(``*LRN? 62`` without an ASU) is listed in ``skipped`` with its command (the run's audit keeps it). The kinds are
those of ``service/evidence.py`` (v2.1: also the ASU/SCUU/phase-compensation ``*LRN?`` types,
``CORRL?``/``DCORR?``/``CORRDT?`` and the WGFMU library's error strings, warning summaries and file version).
Simulator runs and simulated probes are refused (fixtures never come from the simulator).

**Record** (``record``): a draft ``ValidationRecord`` in ``work/bringup/records/<stage>-<recipe id|stage>-<UTC>.yaml``
from hardware runs only. Refused, before anything is read, for simulator run ids (``S…``) and on a station whose
backend is not visa; refused for runs whose manifest says another backend, whose files changed since the run, or
whose recipe definition changed since: the record pins the recipe's definition digest, compared with the digest each
run stored when it started (a status, provenance, card or comment edit leaves it; a run archived before the manifest
stored it is compared by its recipe file digest). The station's ``*IDN?`` serial number is kept only as its sha256
(``RecordStation.serial_sha256``; records are committed), model and firmware in clear. A recipe record when the runs are
of one recipe that has checks in the stage (or ``recipe_id`` names it), else the stage record. Measured values are
copied from the runs (analysis results, quality noise per column, ``kind_result``, cleanup verification and the
``LOP?`` codes after it, the audit timings of ``service/evidence.py``, probe lines), never edited; each stage check
(``StageFrontmatter.checks``) is matched with them and judged against its tolerance when a reference was given
(``references``: check id, optionally ``@RUN_ID``, to value) or not needed. ``reviewer`` stays empty. The draft is
schema version 2 and embeds the step ledger's entries of the stage (``ValidationRecord.steps``): the reviewer signs
the step list and it travels with the record; a stage record whose steps are incomplete gets a note naming them.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup.ledger import load_stage
from b1500_test_agent.models.common import Backend
from b1500_test_agent.models.station import Identity
from b1500_test_agent.models.validation import (
    BRINGUP_WORK_DIR,
    DRAFTS_DIR,
    FIXTURES_DIR,
    RECORD_SCHEMA_VERSION,
    STAGE_ORDER,
    STAGES,
    CapturedExchange,
    CapturedFixture,
    CaptureReport,
    ProbeFacts,
    RecordDraft,
    RecordDut,
    RecordMeasurement,
    RecordRun,
    RecordStation,
    RunFacts,
    StageCheck,
    StageFrontmatter,
    ValidationRecord,
)
from b1500_test_agent.service import B1500Admin, B1500Service
from b1500_test_agent.service import evidence as evidence_reader

# == shared helpers ==================================================================================================

RUN_ID = re.compile(r"^[SH]\d{8}T\d{6}Z-[0-9a-f]{4}$")
REFERENCE = re.compile(r"^(?P<check>[a-z][a-z0-9_]*)(?:@(?P<run>[SH]\d{8}T\d{6}Z-[0-9a-f]{4}))?=(?P<value>.+)$")
NO_SIM_RECORD = ("records and fixtures come only from hardware runs (H..., backend visa); a simulator run never "
                 "becomes one, rehearsal or not")
REHEARSAL_STEP = ("rehearsal: say which record the stage would draft on hardware; never write a record, fixture or "
                  "validation/hw/ file by hand")


def _now(now: datetime | None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(UTC)


def _stamp(now: datetime) -> str:
    """Windows-safe UTC file stamp ``20261201T093012Z`` (no ``:``)."""
    return now.strftime("%Y%m%dT%H%M%SZ")


def _bringup_dir(bundle: Any) -> Path:
    return Path(bundle.paths.work_dir) / BRINGUP_WORK_DIR


def _refused(result_type: Any, backend: Backend, message: str, steps: Sequence[str] = (), **extra: Any) -> Any:
    return result_type(ok=False, status="refused", error_code="invalid_input", backend=backend,
                       simulated=backend == "sim", message=message, next_steps=list(steps), **extra)


def _simulated_runs(sources: Iterable[str]) -> list[str]:
    return [s for s in sources if RUN_ID.match(s) and s.startswith("S")]


# == capture =========================================================================================================

PG = "Keysight B1500 Series Programming Guide, Edition 15"
WG = "Keysight B1530A User's Guide, Edition 8"
FORMAT_PAGES: dict[str, str] = {
    "fmt1": f"{PG}, PDF 46-55 (printed 1-26 to 1-35, Tables 1-6 to 1-12), PDF 436-438 (FMT)",
    "fmt5": f"{PG}, PDF 46-55 (Tables 1-6 to 1-12), PDF 437 (FMT 5: every element ends with ',')",
    "idn": f"{PG}, PDF 440 (printed 4-122, *IDN? response)",
    "unt": f"{PG}, PDF 545 (printed 4-227, UNT? response)",
    "errx": f"{PG}, PDF 432 (printed 4-114, ERRX? response)",
    "lop": f"{PG}, PDF 446-447 (printed 4-128 to 4-129, LOP? response, Table 4-26)",
    "stb": f"{PG}, PDF 523 (printed 4-205, *STB?), PDF 76-77 (status byte bits)",
    "tst": f"{PG}, PDF 540-541 (printed 4-222 to 4-223, *TST?/*CAL? result, Table 4-32)",
    "lrn": f"{PG}, PDF 448 (printed 4-130, *LRN? type 31 response)",
    "ermod": f"{PG}, PDF 421 (printed 4-103, ERMOD? response)",
    "erssp": f"{PG}, PDF 434 (printed 4-116, ERSSP? port response)",
    "spst": f"{PG}, PDF 513-514 (printed 4-195 to 4-196, SPST? response)",
    "corrst": f"{PG}, PDF 388 (printed 4-70, CORRST? response)",
    "adj": f"{PG}, PDF 355-356 (printed 4-37 to 4-38, ADJ? response)",
    "lrn62": f"{PG}, PDF 451 (printed 4-133, *LRN? type 62: SAP items, ASU path per SMU)",
    "lrn63": f"{PG}, PDF 451 (printed 4-133, *LRN? type 63: SAR items, ASU 1 pA auto ranging)",
    "lrn81": f"{PG}, PDF 452 (printed 4-134, *LRN? type 81: SSP items, SCUU path), PDF 520 (SSP)",
    "lrn90": f"{PG}, PDF 452 (printed 4-134, *LRN? type 90: ADJ items, phase compensation mode), PDF 355 (ADJ)",
    "corrl": f"{PG}, PDF 385 (printed 4-67, CORRL? response: list length or one frequency)",
    "dcorr": f"{PG}, PDF 389-390 (printed 4-71 to 4-72, DCORR? response)",
    "corrdt": f"{PG}, PDF 384 (printed 4-66, CORRDT? response)",
    "wgfmu_error": f"{WG}, PDF 97 (printed 4-27, the library's error string), PDF 148 (printed 4-78, return codes)",
    "wgfmu_warnings": f"{WG}, PDF 119 (printed 4-49, the warning summary string), PDF 138 (printed 4-68, Table 4-4)",
    "wgfmu_version": f"{WG}, PDF 38 (printed 2-16, installing the instrument library: the x64 wgfmu.dll)",
}
"""Programming Guide pages of each fixture kind's response format (the fixture loader needs a ``PDF <page>``)."""
ANONYMIZED_SERIAL = "0"


def capture(service: B1500Service, sources: Sequence[str]) -> CaptureReport:
    """Write anonymized golden fixtures of hardware runs and probe records (module docstring)."""
    runs = [s for s in sources if RUN_ID.match(s)]
    args = {"sources": list(sources), "run_id": runs[0] if runs else None}
    return B1500Admin(service).call("bringup_capture", args, CaptureReport,
                                    lambda bundle: _capture(bundle, list(sources)))


def record_station(name: str, identity: Identity | None) -> RecordStation:
    """The station block of a record: the ``*IDN?`` with its serial replaced by ``0`` (as the fixtures), model and
    firmware in clear and the sha256 of the serial (UTF-8, stripped), so a committed record names its instrument
    without its serial number."""
    if identity is None:
        return RecordStation(name=name)
    serial = identity.serial.strip()
    parts = identity.raw.strip().split(",")
    idn = ",".join([*parts[:2], ANONYMIZED_SERIAL, *parts[3:]]) if len(parts) == 4 else ""
    return RecordStation(name=name, idn=idn, model=identity.model.strip(), firmware=identity.firmware,
                         serial_sha256=hashlib.sha256(serial.encode("utf-8")).hexdigest() if serial else None)


def _anonymize(exchange: CapturedExchange) -> tuple[CapturedExchange, list[str]]:
    """The ``*IDN?`` serial replaced by ``0`` (the manual's own example answers ``0``, PG PDF 440)."""
    parts = exchange.response.split(",")
    if exchange.kind != "idn" or len(parts) != 4 or parts[2].strip() == ANONYMIZED_SERIAL:
        return exchange, []
    parts[2] = ANONYMIZED_SERIAL
    expect = dict(exchange.expect) if isinstance(exchange.expect, dict) else exchange.expect
    if isinstance(expect, dict):
        expect["serial"] = ANONYMIZED_SERIAL
    return exchange.model_copy(update={"response": ",".join(parts), "expect": expect}), [
        "serial number replaced by 0 (anonymized; the manual's own example answers 0, PG PDF 440)"]


def fixture_text(exchange: CapturedExchange, source: str, notes: Sequence[str]) -> str:
    """One fixture file in the ``tests/fixtures/flex/`` convention (``tests/support/flex_fixtures.py``)."""
    lines = [f"# source: {source}; response format: {FORMAT_PAGES[exchange.kind]}", f"# kind: {exchange.kind}",
             f"# command: {exchange.command}"]
    if exchange.problem is not None:
        lines.append(f"# note: the driver parser rejected this answer: {exchange.problem}")
    elif exchange.kind in ("fmt1", "fmt5"):
        lines.append(f"# terminator: {exchange.terminator}")
        lines += [f"# point: {point}" for point in exchange.points]
    else:
        lines.append(f"# expect: {json.dumps(exchange.expect, ensure_ascii=False)}")
    lines += [f"# note: {note}" for note in notes]
    return "\n".join([*lines, exchange.response]) + "\n"


def _capture_sources(bundle: Any, sources: list[str]) -> tuple[list[tuple[str, str, list[CapturedExchange]]],
                                                                str | None]:
    """``[(tag, capture description, exchanges)]`` of every source, or a refusal message."""
    found: list[tuple[str, str, list[CapturedExchange]]] = []
    for source in sources:
        if RUN_ID.match(source):
            facts = evidence_reader.run_facts(bundle, source)
            manifest = facts.manifest
            if manifest.backend != "visa":
                return [], f"run {source} ran on backend {manifest.backend}: {NO_SIM_RECORD}"
            if facts.changed_files:
                return [], f"run {source}: files changed since the run ({', '.join(facts.changed_files)})"
            when = manifest.started_at.astimezone(UTC).date().isoformat()
            found.append((source, f"hardware capture of run {source} ({when}, b1500 bringup capture)",
                          facts.exchanges))
        else:
            probe = evidence_reader.probe_facts(bundle, source)
            if probe.report.backend != "visa":
                return [], f"{probe.path} is a SIMULATED probe: {NO_SIM_RECORD}"
            tag = Path(probe.path).stem
            when = probe.report.taken_at.date().isoformat() if probe.report.taken_at else "date unknown"
            found.append((tag, (f"hardware capture of probe record {Path(probe.path).name} ({when}, b1500 bringup "
                               "capture)"), probe.exchanges))
    return found, None


def _capture(bundle: Any, sources: list[str]) -> CaptureReport:
    backend: Backend = bundle.backend
    if not sources:
        return _refused(CaptureReport, backend, "name hardware run ids (H...) or probe (the newest probe record)")
    simulated = _simulated_runs(sources)
    if simulated:
        return _refused(CaptureReport, backend, f"refused: {', '.join(simulated)}: {NO_SIM_RECORD}",
                        [REHEARSAL_STEP])
    found, problem = _capture_sources(bundle, sources)
    if problem is not None:
        return _refused(CaptureReport, backend, f"refused: {problem}", [REHEARSAL_STEP])
    root = _bringup_dir(bundle) / FIXTURES_DIR
    written: list[CapturedFixture] = []
    skipped: list[str] = []
    for tag, description, exchanges in found:
        seen: set[tuple[str, str, str]] = set()
        counts: dict[str, int] = {}
        for raw in exchanges:
            key = (raw.kind, raw.command, raw.response)
            if key in seen:
                continue
            seen.add(key)
            if "\n" in raw.response or "\r" in raw.response:
                skipped.append(f"{tag}: {raw.command}: multi-line answer (not a single-line fixture)")
                continue
            if not raw.response.strip():  # e.g. *LRN? 62 without an ASU: a fact, kept in the audit and named here
                skipped.append(f"{tag}: {raw.command}: empty answer (a fixture needs a body line; the audit keeps it)")
                continue
            exchange, notes = _anonymize(raw)
            counts[exchange.kind] = counts.get(exchange.kind, 0) + 1
            folder = root / tag / ("unparsed" if exchange.problem else "")
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{exchange.kind}_{counts[exchange.kind]:02d}.txt"
            with path.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(fixture_text(exchange, description, notes))
            written.append(CapturedFixture(path=bundle.paths.display(path), kind=exchange.kind,
                                           command=exchange.command, source=tag, parsed=exchange.problem is None))
    folder = bundle.paths.display(root)
    unparsed = sum(not w.parsed for w in written)
    message = f"{len(written)} fixture file(s) from {len(found)} source(s) written to {folder}"
    if unparsed:
        message += f"; {unparsed} answer(s) the parser rejected are in unparsed/ (a parser finding)"
    steps = [("the human reviews the files and moves them to tests/fixtures/hw/ (OD-7); a developer adds the parser "
             "tests")]
    return CaptureReport(ok=True, status="ok", backend=backend, simulated=backend == "sim", message=message,
                         next_steps=steps, written=written, skipped=skipped, folder=folder)


# == record ==========================================================================================================


def record(service: B1500Service, stage: str, run_ids: Sequence[str] = (), *, recipe_id: str | None = None,
           probe: str | None = None, references: Sequence[str] = (), operator: str = "",
           dut_instance: str | None = None, notes: Sequence[str] = (), now: datetime | None = None) -> RecordDraft:
    """Draft a validation record of ``stage`` from hardware runs (module docstring)."""
    args = {"stage": stage, "run_id": run_ids[0] if run_ids else None, "run_ids": list(run_ids),
            "recipe_id": recipe_id, "probe": probe}
    return B1500Admin(service).call(
        "bringup_record", args, RecordDraft,
        lambda bundle: _record(service, bundle, stage, list(run_ids), recipe_id=recipe_id, probe=probe,
                               references=list(references), operator=operator, dut_instance=dut_instance,
                               notes=list(notes), now=_now(now)))


def parse_references(items: Sequence[str]) -> dict[tuple[str, str | None], float]:
    """``CHECK=VALUE`` / ``CHECK@RUN_ID=VALUE`` -> {(check, run id or None): value}; raises ``ValueError``."""
    parsed: dict[tuple[str, str | None], float] = {}
    for item in items:
        match = REFERENCE.match(item.strip())
        if match is None:
            raise ValueError(f"reference {item!r} is not CHECK=VALUE or CHECK@RUN_ID=VALUE")
        try:
            parsed[(match["check"], match["run"])] = float(match["value"])
        except ValueError:
            raise ValueError(f"reference {item!r}: {match['value']!r} is not a number") from None
    return parsed


def _method_text(result: Any) -> str:
    text = result.method
    if result.window is not None:
        text += f", window {result.window.low:g}..{result.window.high:g} {result.window.unit}"
    return text


def _unit_of(column: str) -> str:
    return {"I": "A", "V": "V", "C": "F", "T": "s"}.get(column.rsplit("_", 1)[-1], "")


def _candidates(facts: list[RunFacts], probe: ProbeFacts | None) -> list[RecordMeasurement]:
    """Every value the runs and the probe record hold (copied, never edited)."""
    found: list[RecordMeasurement] = []
    for item in facts:
        run_id = item.manifest.run_id
        for result in item.analyses:
            if result.outcome == "ok":
                found.append(RecordMeasurement(quantity=result.quantity, value=result.value, unit=result.unit,
                                               observed=result.classification or "", run_id=run_id,
                                               method=_method_text(result)))
        for column, noise in (item.quality.noise if item.quality else {}).items():
            name = re.sub(r"[^A-Za-z0-9_]", "_", f"noise_{column}")
            found.append(RecordMeasurement(quantity=name, value=noise, unit=_unit_of(column), run_id=run_id,
                                           method="quality_report noise (robust estimate)"))
        control = getattr(item.manifest.cleanup, "positive_control", None)  # LOP? right after CN (WP6.2)
        if control is not None:
            shown = control.model_dump_json() if hasattr(control, "model_dump_json") else json.dumps(control)
            found.append(RecordMeasurement(quantity="positive_control", observed=shown[:300], run_id=run_id,
                                           method="run manifest cleanup.positive_control"))
        after = getattr(item.manifest.cleanup, "outputs_after", None)  # LOP? of every slot after the cleanup
        if after:
            codes = ", ".join(f"{slot}: {code}" for slot, code in sorted(after.items()))
            found.append(RecordMeasurement(quantity="outputs_after", run_id=run_id, observed=codes,
                                           method="run manifest cleanup.outputs_after"))
        for name, seconds in sorted(item.timings.items()):  # v2.1: facts that otherwise live only in the audit
            found.append(RecordMeasurement(quantity=name, value=seconds, unit="s", run_id=run_id,
                                           method="run audit dur_ms (slowest call; readback: per value)"))
        for key, value in item.manifest.kind_result.items():
            if re.match(r"^[A-Za-z][A-Za-z0-9_]{0,63}$", key):
                numeric = isinstance(value, int | float) and not isinstance(value, bool)
                found.append(RecordMeasurement(quantity=key, value=float(value) if numeric else None,
                                               observed="" if numeric else str(value), run_id=run_id,
                                               method="kind_result"))
    for line in probe.report.checks if probe else []:
        verdict = {"PASS": True, "FAIL": False}.get(line.status)
        found.append(RecordMeasurement(quantity=re.sub(r"[^A-Za-z0-9_]", "_", line.name.strip()) or "probe",
                                       observed=f"{line.status}: {line.detail}", method="b1500 doctor --probe",
                                       passed=verdict))
    return found


def _cleanup_measurement(check: StageCheck, facts: list[RunFacts]) -> RecordMeasurement:
    verified = [(f.manifest.run_id, f.manifest.cleanup.verified if f.manifest.cleanup else "not run") for f in facts]
    return RecordMeasurement(check=check.id, quantity="cleanup", observed=", ".join(f"{r}: {v}" for r, v in verified)
                             or "no runs", method="run manifest cleanup", reference_source=check.reference,
                             tolerance=check.text, passed=all(v == "lop" for _, v in verified) if verified else None)


def _measurements(checks: list[StageCheck], facts: list[RunFacts], probe: ProbeFacts | None,
                  references: Mapping[tuple[str, str | None], float]) -> list[RecordMeasurement]:
    """Each check matched with the candidates (module docstring), then the unmatched candidates."""
    candidates = _candidates(facts, probe)
    used: set[int] = set()
    out: list[RecordMeasurement] = []
    for check in checks:
        if check.quantity == "cleanup":
            out.append(_cleanup_measurement(check, facts))
            continue
        matches = [i for i, m in enumerate(candidates) if m.quantity == check.quantity
                   and (check.method is None or m.method.split(",")[0] in (check.method, "b1500 doctor --probe"))]
        if not matches:
            out.append(RecordMeasurement(check=check.id, quantity=check.quantity, unit=check.unit,
                                         observed="not measured in the given runs", reference_source=check.reference,
                                         tolerance=check.text))
            continue
        for index in matches:
            used.add(index)
            found = candidates[index]
            reference = references.get((check.id, found.run_id), references.get((check.id, None)))
            passed = check.tolerance.check(found.value, reference) if check.tolerance else found.passed
            out.append(found.model_copy(update={"check": check.id, "reference": reference, "passed": passed,
                                                "reference_source": check.reference, "tolerance": check.text}))
    out += [m for i, m in enumerate(candidates) if i not in used]
    return out


def _result(measurements: list[RecordMeasurement], checks: list[StageCheck]) -> str:
    """``fail`` when a check failed; ``pass`` when every judged check (a tolerance, ``cleanup`` or a probe line)
    passed and none is undecided; else ``""`` (recorded-only checks are left to the reviewer)."""
    judged = {c.id for c in checks if c.tolerance is not None or c.quantity == "cleanup"}
    decided = [m.passed for m in measurements if m.check is not None and (m.check in judged or m.passed is not None)]
    if any(p is False for p in decided):
        return "fail"
    return "pass" if decided and all(p is True for p in decided) else ""


def _run_record(item: RunFacts) -> RecordRun:
    manifest = item.manifest
    return RecordRun(run_id=manifest.run_id, recipe_id=manifest.recipe_id, recipe_file_sha256=manifest.recipe_sha,
                     plan_hash=manifest.plan_hash, pin_map=manifest.plan.request.pin_map,
                     dut_profile=manifest.plan.request.dut_profile, started_at=manifest.started_at,
                     outcome=manifest.outcome,
                     cleanup=manifest.cleanup.verified if manifest.cleanup is not None else "not run",
                     quality_verdict=manifest.quality_verdict, status_counts=dict(manifest.status_counts))


def _load_runs(bundle: Any, run_ids: list[str]) -> tuple[list[RunFacts], str | None]:
    facts = []
    for run_id in run_ids:
        item = evidence_reader.run_facts(bundle, run_id)
        if item.manifest.backend != "visa":
            return [], f"run {run_id} ran on backend {item.manifest.backend}: {NO_SIM_RECORD}"
        if item.changed_files:
            return [], (f"run {run_id}: files changed since the run ({', '.join(item.changed_files)}); evidence "
                       "must be the archive as written")
        facts.append(item)
    return facts, None


def _record_recipe(front: StageFrontmatter, facts: list[RunFacts], recipe_id: str | None) -> tuple[str | None,
                                                                                                    str | None]:
    """``(recipe id of the record or None for the stage record, refusal or None)``."""
    recipes = list(dict.fromkeys(f.manifest.recipe_id for f in facts))
    if recipe_id is not None:
        if recipe_id not in front.recipes:
            return None, f"stage {front.stage} does not run {recipe_id} (its recipes: {', '.join(front.recipes)})"
        others = sorted(set(recipes) - {recipe_id})
        if others or not facts:
            return None, f"a {recipe_id} record lists only runs of {recipe_id}" + (f" (got {others})" if others
                                                                                    else " (none given)")
        return recipe_id, None
    if len(recipes) == 1 and front.checks_for(recipes[0]):
        return recipes[0], None
    return None, None


def _record(service: B1500Service, bundle: Any, stage: str, run_ids: list[str], *, recipe_id: str | None,
            probe: str | None, references: list[str], operator: str, dut_instance: str | None, notes: list[str],
            now: datetime) -> RecordDraft:
    backend: Backend = bundle.backend
    simulated = _simulated_runs(run_ids)
    if simulated:
        return _refused(RecordDraft, backend, f"refused: {', '.join(simulated)} is a simulator run: {NO_SIM_RECORD}",
                        [REHEARSAL_STEP])
    if stage not in STAGES:
        return _refused(RecordDraft, backend, f"unknown stage {stage!r}; stages: {', '.join(STAGE_ORDER)}")
    malformed = [r for r in run_ids if not RUN_ID.match(r)]
    if malformed:
        return _refused(RecordDraft, backend, f"not run ids: {', '.join(malformed)} (H + UTC stamp + 4 hex)")
    if backend != "visa":
        return _refused(RecordDraft, backend, f"refused: this station runs backend {backend}; records are drafted "
                                              "only on the lab PC with backend visa", [REHEARSAL_STEP])
    path, front, problem = load_stage(bundle.paths.repo_root, stage)
    if front is None:
        return _refused(RecordDraft, backend, problem or f"stage {stage} has no stage file "
                                                         f"({bundle.paths.display(path)}): not ready")
    try:
        parsed = parse_references(references)
    except ValueError as exc:
        return _refused(RecordDraft, backend, str(exc))
    unknown = sorted({c for c, _ in parsed} - {c.id for c in front.checks})
    if unknown:
        return _refused(RecordDraft, backend, f"stage {stage} has no check(s) {unknown}; its checks: "
                                              f"{', '.join(c.id for c in front.checks) or 'none'}")
    facts, refusal = _load_runs(bundle, run_ids)
    if refusal is None:
        key, refusal = _record_recipe(front, facts, recipe_id)
    if refusal is not None:
        return _refused(RecordDraft, backend, f"refused: {refusal}")
    probe_facts = evidence_reader.probe_facts(bundle, probe) if probe else None
    if probe_facts is not None and probe_facts.report.backend != "visa":
        return _refused(RecordDraft, backend, f"refused: {probe_facts.path} is a SIMULATED probe: {NO_SIM_RECORD}")
    version = digest = None
    if key is not None:
        recipe = evidence_reader.recipe_facts(service, bundle, key)
        stale = [f.manifest.run_id for f in facts if (
            f.manifest.recipe_definition_sha256 != recipe.definition_sha256
            if f.manifest.recipe_definition_sha256 is not None else f.manifest.recipe_sha != recipe.file_sha256)]
        if stale:
            return _refused(RecordDraft, backend, f"refused: the recipe definition of {key} changed since run(s) "
                                                  f"{', '.join(stale)}; re-run the stage with the current recipe")
        version, digest = recipe.version, recipe.definition_sha256
    checks = front.checks_for(key)
    measurements = _measurements(checks, facts, probe_facts, parsed)
    steps, missing_steps = bringup_steps.record_steps(service, bundle, stage)
    first = facts[0].manifest if facts else None
    identity = first.identity if first else (probe_facts.report.identity if probe_facts else None)
    started = first.started_at.astimezone(UTC) if first else now
    auto = [(f"drafted by b1500 bringup record at {now.isoformat(timespec='seconds').replace('+00:00', 'Z')} from "
            f"{len(facts)} hardware run(s){' and ' + probe_facts.path if probe_facts else ''}; values copied from "
            "the run archive, never edited")]
    draft = ValidationRecord(
        schema_version=RECORD_SCHEMA_VERSION, stage=stage, recipe_id=key, recipe_version=version,
        recipe_sha256=digest,
        station=record_station(bundle.station.name, identity),
        dut=RecordDut(profile=(first.plan.request.dut_profile or "") if first else "",
                      instance=dut_instance or (first.dut_instance or "" if first else "")),
        runs=[f.manifest.run_id for f in facts], evidence=[_run_record(f) for f in facts],
        probe=probe_facts.path if probe_facts else None, measurements=measurements,
        result=_result(measurements, checks), operator=operator.strip(), date=started.date().isoformat(),
        notes=[*notes, *auto], steps=steps)  # type: ignore[arg-type]
    folder = _bringup_dir(bundle) / DRAFTS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{stage}-{key or 'stage'}-{_stamp(now)}.yaml"
    header = (f"# DRAFT hardware validation record (b1500 bringup record; schema models/validation.py "
              f"ValidationRecord).\n# Review it against the raw runs; then the reviewer (a human) fills reviewer and "
              f"reviewed_on and moves it to validation/hw/{draft.file_name()}.\n")
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(header + yaml.safe_dump(draft.model_dump(mode="json"), sort_keys=False, allow_unicode=True,
                                             width=120))
    shown = bundle.paths.display(target)
    open_checks = sorted({m.check for m in measurements if m.passed is None and any(
        c.id == m.check and c.tolerance is not None for c in checks)})
    remarks = [(f"checks without a decision: {', '.join(open_checks)} (give the human's reference values with "
               "--reference CHECK=VALUE, or the reviewer judges them)")] if open_checks else []
    if key is None and missing_steps:
        remarks.append(f"steps of {stage} not passed yet: {', '.join(missing_steps[:12])} (record them with `uv run "
                       f"b1500 bringup done`, then draft the stage record again: the record lists {len(steps)} "
                       "ledger steps)")
    steps = [(f"show the human {shown}; the reviewer checks it against the raw runs, fills reviewer and reviewed_on "
             f"and moves it to validation/hw/{draft.file_name()} (human only)")]
    return RecordDraft(ok=True, status="ok", backend=backend, simulated=False, stage=stage, path=shown,
                       record=draft, notes=remarks, next_steps=steps,
                       message=f"draft {draft.key} record of stage {stage} written to {shown} (result "
                               f"{draft.result or 'undecided'}; reviewer empty)")
