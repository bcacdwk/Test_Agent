"""``b1500 bringup propose-station`` and ``status``.

Imports only ``service``, ``models``, ``records``, ``steps`` and ``ledger``. The instrument is read only through
``B1500Admin.read_inventory`` (``*IDN?`` and ``UNT?``). ``propose_station`` fits the active station profile (the
committed example while ``config/local/station.yaml`` is missing) to the live inventory: installed modules with their
aliases kept where the type matches, switch inputs of missing modules set to ``null`` and changed switches
``unverified``, cables and corrections of vanished aliases dropped. It writes ``work/bringup/station.proposed.yaml``
and returns the diff against the local file; after the human's review it is adopted with ``b1500 config adopt --by
NAME``. ``bringup_status`` shows each stage's records
(reviewed in ``validation/hw/``, drafts in ``work/bringup/records/``) and steps: ``signed`` when every record is
reviewed and every step passed, ``rehearsed`` on the simulator (never signed). A step the human deferred never counts
as passed (its stage stays unsigned); when the owner accepted it as an exception
(``validation/hw/exceptions/<step>.yaml``, human only) and every other step passed, the stage is
``signed_with_exceptions``, done but never ``signed``, and each exception is named. A recipe without a run that every
step of its stage running it has optional or accepted needs no record.
"""

from __future__ import annotations

import difflib
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from b1500_test_agent.bringup import steps as bringup_steps
from b1500_test_agent.bringup.ledger import accepted_exceptions, load_record, load_stage, needed_record_keys
from b1500_test_agent.bringup.records import _bringup_dir
from b1500_test_agent.models.bringup import StationProposal
from b1500_test_agent.models.common import Backend, ErrorCode
from b1500_test_agent.models.routing import SwitchSpec
from b1500_test_agent.models.station import (
    ASU_SCUU_SMU_TYPES,
    MODULE_TYPE_BY_MODEL,
    SMU_TYPES,
    SWITCH_INPUT_TYPES,
    TWO_CHANNEL_TYPES,
    ModuleInventory,
    ModuleSlot,
    StationProfile,
)
from b1500_test_agent.models.validation import (
    DRAFTS_DIR,
    STAGE_ORDER,
    STAGES,
    VALIDATION_DIR,
    AcceptedException,
    BringupStatus,
    RecordItemState,
    StageProgress,
    StageRecordItem,
    StageStateName,
    ValidationRecord,
    reviewed_record_problems,
)
from b1500_test_agent.service import B1500Admin, B1500Service

BRINGUP_DIR = "bringup"
PROPOSAL_FILE = "station.proposed.yaml"
PROVENANCE = "Proposed by b1500 bringup propose-station"
"""Prefix of the provenance note; a new proposal replaces the old note."""

ALIAS_PREFIX = {"MFCMU": "CMU", "HVSPGU": "SPGU", "WGFMU": "WGFMU"}
"""Default alias prefix per module type (SMU types: ``SMU``), followed by the slot number as in the lab code."""

HEADER = """\
# Station profile PROPOSED by `b1500 bringup propose-station`; schema: StationProfile.
# Generated from the live *IDN? / UNT? answers and the base profile named below; not used until a human reviews it
# and it is adopted into config/local/station.yaml (b1500 config adopt; an agent names the reviewer with --by).
# Switch wiring stays null / unverified until a human records it (bring-up L7).
# base: {base}
# backend: {backend}{simulated}
"""


def _default_alias(module_type: str, slot: int) -> str:
    return f"{'SMU' if module_type in SMU_TYPES else ALIAS_PREFIX.get(module_type, module_type)}{slot}"


def _modules(inventory: ModuleInventory, base: StationProfile, notes: list[str]) -> list[ModuleSlot]:
    """The installed modules as station entries (alias kept where slot and type match, else ``<TYPE><slot>``)."""
    by_slot = {m.slot: m for m in base.modules}
    taken = {s.id for s in base.switches}
    modules: list[ModuleSlot] = []
    for installed in sorted(inventory.modules, key=lambda m: m.slot):
        module_type = MODULE_TYPE_BY_MODEL.get(installed.model)
        if module_type is None:
            notes.append(f"slot {installed.slot}: model {installed.model} is not a module type this kernel knows; "
                         "left out (a reviewed code change adds it)")
            continue
        slot = installed.slot
        channels = [slot * 100 + 1, slot * 100 + 2] if module_type in TWO_CHANNEL_TYPES else [slot]
        previous = by_slot.get(slot)
        alias = previous.alias if previous is not None and previous.type == module_type else None
        if alias is None or alias in taken:
            alias = _default_alias(module_type, slot)
            while alias in taken:
                alias += "x"
        taken.add(alias)
        if previous is None:
            notes.append(f"slot {slot}: {installed.model} added (not in the base profile)")
        elif previous.model != installed.model:
            notes.append(f"slot {slot}: {previous.model} in the base profile, {installed.model} installed")
        modules.append(ModuleSlot(slot=slot, model=installed.model, type=module_type, channels=channels,
                                  alias=alias))
    for slot, previous in sorted(by_slot.items()):
        if not any(m.slot == slot for m in modules) and not any(i.slot == slot for i in inventory.modules):
            notes.append(f"slot {slot}: {previous.model} in the base profile, nothing installed; removed")
    return modules


def _fit_switch(switch: SwitchSpec, modules: list[ModuleSlot], *, force_unverified: bool,
                notes: list[str]) -> dict[str, Any] | None:
    """The switch as a station entry fitted to ``modules`` (``None``: its own module is missing, dropped)."""

    def module_of(channel: int) -> ModuleSlot | None:
        normalized = channel * 100 + 1 if channel <= 10 else channel
        return next((m for m in modules if any((c * 100 + 1 if c <= 10 else c) == normalized for c in m.channels)),
                    None)

    data = switch.model_dump(mode="json")
    changed = False
    for output, port in data["ports"].items():
        if switch.kind != "selector_16440a":
            owner = module_of(port["index"])
            fits = owner is not None and (owner.type == "WGFMU" if switch.kind == "rsu"
                                          else owner.type in ASU_SCUU_SMU_TYPES)
            if not fits:
                notes.append(f"switch {switch.id}: its channel {port['index']} is not installed; switch left out")
                return None
        for side, channel in port["inputs"].items():
            if channel is None:
                continue
            owner = module_of(channel)
            allowed = ASU_SCUU_SMU_TYPES if side == "smu" and switch.kind in ("asu", "scuu") else \
                SWITCH_INPUT_TYPES[side]
            if owner is None or owner.type not in allowed:
                port["inputs"][side] = None
                changed = True
                notes.append(f"switch {switch.id}.{output}: input {side} -> channel {channel} is not installed; set "
                             "to null (unknown)")
    if changed or force_unverified:
        data["certainty"] = "unverified"
    return data


def _normalized(station: StationProfile, *, provenance: bool = True) -> str:
    """The profile as YAML (one dump for the file and both sides of the diff); ``provenance=False`` leaves out the
    provenance note, so two proposals of the same station compare equal whenever they were made."""
    data = station.model_dump(mode="json")
    if not provenance:
        data["notes"] = [n for n in data["notes"] if not n.startswith(PROVENANCE)]
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120)


def _failure(message: str, code: ErrorCode, backend: Backend = "sim") -> StationProposal:
    return StationProposal(ok=False, status="busy" if code == "instrument_busy" else "error", error_code=code,
                           backend=backend, simulated=backend == "sim", message=message,
                           next_steps=["fix the reported problem, then run b1500 bringup propose-station again"])


def propose_station(service: B1500Service, *, now: datetime | None = None) -> StationProposal:
    """Read ``*IDN?``/``UNT?`` read-only and write ``work/bringup/station.proposed.yaml``."""
    report = service.config.check()
    if not report.ok:
        problems = "; ".join(f"{p.file or 'config'}: {p.message}" for p in report.problems[:3])
        return _failure(f"configuration invalid: {problems} (b1500 config check)", "invalid_config",
                        report.backend or "sim")
    bundle = service.config.get()
    backend = bundle.backend
    reading = B1500Admin(service).read_inventory()
    if not reading.ok or reading.identity is None or reading.inventory is None:
        return _failure(f"cannot read the instrument: {reading.message}", reading.error_code or "internal",
                        backend)
    identity, inventory = reading.identity, reading.inventory
    if identity.model.strip() != "B1500A":
        return _failure(f"the instrument identifies as {identity.raw!r}; this kernel supports the B1500A "
                                 "only", "instrument_error", backend)
    used = bundle.files["station"]
    base = bundle.station
    from_example = used.source == "example"
    notes: list[str] = []
    modules = _modules(inventory, base, notes)
    if not modules:
        return _failure("the instrument lists no module this kernel knows; nothing to propose",
                        "instrument_error", backend)
    same_inventory = {(m.slot, m.model) for m in modules} == {(m.slot, m.model) for m in base.modules}
    switches = [fitted for switch in base.switches
                if (fitted := _fit_switch(switch, modules, force_unverified=from_example or not same_inventory,
                                          notes=notes)) is not None]
    aliases = {m.alias for m in modules}
    cmu_aliases = {m.alias for m in modules if m.type == "MFCMU"}
    data = base.model_dump(mode="json")
    dropped_cables = sorted(set(base.topology.cables) - aliases)
    dropped_corrections = sorted(set(base.corrections) - cmu_aliases)
    if dropped_cables:
        notes.append(f"cable records of {', '.join(dropped_cables)} dropped (alias no longer present)")
    if dropped_corrections:
        notes.append(f"correction standards of {', '.join(dropped_corrections)} dropped (no such MFCMU alias)")
    stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    provenance = (f"{PROVENANCE} at {stamp} from the live identity {identity.raw!r} and module list (backend "
                  f"{backend}{', SIMULATED' if backend == 'sim' else ''}); base {used.path}.")
    data.update(
        name=base.name.removesuffix("-example") if from_example else base.name,
        modules=[m.model_dump(mode="json") for m in modules],
        switches=switches,
        notes=[n for n in base.notes if not n.startswith(PROVENANCE)] + [provenance],
    )
    data["topology"]["cables"] = {k: v for k, v in data["topology"]["cables"].items() if k in aliases}
    data["corrections"] = {k: v for k, v in data["corrections"].items() if k in cmu_aliases}
    try:
        station = StationProfile.model_validate(data)
    except ValidationError as exc:
        return _failure(f"the fitted profile does not validate: {exc.errors()[0]['msg']}", "internal",
                        backend)
    folder = bundle.paths.work_dir / BRINGUP_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / PROPOSAL_FILE
    header = HEADER.format(base=used.path, backend=backend, simulated=" (SIMULATED: a rehearsal, not hardware)"
                           if backend == "sim" else "")
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(header + _normalized(station))
    shown = bundle.paths.display(path)
    diff: list[str] | None = None
    local: str | None = None
    if used.source in ("local", "override"):
        local = used.path
        diff = list(difflib.unified_diff(_normalized(base, provenance=False).splitlines(),
                                         _normalized(station, provenance=False).splitlines(),
                                         fromfile=f"{local} (normalised)", tofile=shown, lineterm=""))
    matches = None if diff is None else not diff
    if diff is None:
        verdict = "no config/local/station.yaml yet: adopting it creates one"
    elif matches:
        verdict = f"identical to {local}"
    else:
        verdict = f"differs from {local} (diff below)"
    flag = "SIMULATED " if backend == "sim" else ""
    message = f"{flag}proposal for {len(modules)} modules written to {shown}; {verdict}"
    steps = [(f"show the human {shown} and the diff; adopt it only after their review: b1500 config adopt {shown} "
              "--as station --by <the reviewer>, then b1500 config check")]
    if any(s.get("certainty") == "unverified" for s in switches):
        steps.append("switch wiring stays null/unverified until the human records it at bring-up L7")
    return StationProposal(ok=True, status="ok", backend=backend, simulated=backend == "sim", message=message,
                           next_steps=steps, path=shown, base=used.path, local=local, diff=diff, notes=notes,
                           identity=identity, inventory=inventory, station=station, matches_local=matches)



# == status ==========================================================================================================


def bringup_status(service: B1500Service) -> BringupStatus:
    """Stages done and next, from ``validation/hw/``, ``work/bringup/records/`` and the step ledger."""
    return B1500Admin(service).call("bringup_status", {}, BringupStatus, lambda bundle: _status(service, bundle))


def _reviewed_records(bundle: Any, notes: list[str]) -> dict[tuple[str, str | None], tuple[str, ValidationRecord]]:
    folder = Path(bundle.paths.repo_root).joinpath(*VALIDATION_DIR)
    found: dict[tuple[str, str | None], tuple[str, ValidationRecord]] = {}
    for path in sorted(folder.glob("*.yaml")) if folder.is_dir() else []:
        try:
            record = load_record(path)
        except ValueError as exc:
            notes.append(f"validation/hw: {exc}")
            continue
        problems = reviewed_record_problems(record, path.name)
        if problems:
            notes.append(f"validation/hw/{path.name}: {'; '.join(problems)} (not counted)")
            continue
        found[(record.stage, record.recipe_id)] = (bundle.paths.display(path), record)
    return found


def _draft_records(bundle: Any, notes: list[str]) -> dict[tuple[str, str | None], str]:
    folder = _bringup_dir(bundle) / DRAFTS_DIR
    found: dict[tuple[str, str | None], str] = {}
    for path in sorted(folder.glob("*.yaml")) if folder.is_dir() else []:
        try:
            record = load_record(path)
        except ValueError as exc:
            notes.append(f"work/bringup/records: {exc}")
            continue
        found[(record.stage, record.recipe_id)] = bundle.paths.display(path)  # newest name wins (UTC stamp)
    return found


def _stage_steps(stage: str, items: list[StageRecordItem], found: bringup_steps.Progress, signed_steps: set[str],
                 excepted: Collection[str]) -> tuple[int, list[str], int]:
    """``(passed, accepted, required)`` steps of ``stage``: passed in the ledger or in the stage's reviewed records (the
    steps after the drafting also count once every record of the stage is reviewed); accepted: the other steps whose
    owner-accepted exception counts (never passed)."""
    specs = found.required.get(stage, [])
    reviewed = bool(items) and all(item.state == "reviewed" for item in items)
    passed = {s.id for s in specs if s.id in found.passed or s.id in signed_steps or (reviewed and s.after_drafting)}
    accepted = [s.id for s in specs if s.id not in passed and s.id in excepted]
    return len(passed), accepted, len(specs)


def _stage_state(items: list[StageRecordItem], done: int, accepted: int, total: int,
                 backend: Backend) -> StageStateName:
    states = {item.state for item in items}
    complete = done + accepted == total
    if states == {"reviewed"} and complete:
        return "signed_with_exceptions" if accepted else "signed"
    if backend == "sim" and complete:
        return "rehearsed"
    if "missing" not in states:
        return "review"
    return "in_progress" if states - {"missing"} or done else "open"


DONE_STATES: frozenset[StageStateName] = frozenset({"signed", "signed_with_exceptions", "rehearsed"})
"""The stage states ``status`` counts as done (it moves on to the next stage)."""


def _exception_text(accepted: AcceptedException) -> str:
    return (f"{accepted.step} accepted by {accepted.accepted_by} on {accepted.accepted_on.isoformat()} "
            f"({accepted.reason.strip()})")


def _status(service: B1500Service, bundle: Any) -> BringupStatus:
    backend: Backend = bundle.backend
    try:
        found = bringup_steps.progress(service, bundle)
    except ValueError as exc:
        return BringupStatus(ok=False, status="refused", error_code="invalid_input", backend=backend,
                             simulated=backend == "sim", message=f"no step sequence: {exc}")
    notes: list[str] = list(found.problems)
    reviewed = _reviewed_records(bundle, notes)
    drafts = _draft_records(bundle, notes)
    exceptions = accepted_exceptions(Path(bundle.paths.repo_root), found.steps, found.entries.values(), notes)
    signed_steps: dict[str, set[str]] = {}
    for (stage, _recipe), (_path, record) in reviewed.items():
        signed_steps.setdefault(stage, set()).update(s.step for s in record.steps if s.verdict == "pass")
    stages: list[StageProgress] = []
    for stage in STAGE_ORDER:
        path, front, problem = load_stage(bundle.paths.repo_root, stage)
        if problem:
            notes.append(problem)
        if front is None:
            stages.append(StageProgress(stage=stage, title=STAGES[stage][1], state="no_stage_file"))
            continue
        items = []
        specs = found.steps.stages.get(stage, [])
        needed = needed_record_keys(front, specs, found.ran, exceptions)
        skipped = [key for key in front.record_keys() if key is not None and key not in needed]
        without = needed_record_keys(front, specs, found.ran)
        optional = [key for key in skipped if key not in without]
        if optional:
            notes.append(f"{stage}: no record needed for {', '.join(optional)} (optional in every step of the stage, "
                         "no run on this backend)")
        if len(optional) < len(skipped):
            notes.append(f"{stage}: no record needed for {', '.join(k for k in skipped if k not in optional)} (only "
                         "steps the owner accepted as exceptions need it, no run on this backend)")
        for recipe_id in needed:
            key = (stage, recipe_id)
            state: RecordItemState = "reviewed" if key in reviewed else "draft" if key in drafts else "missing"
            items.append(StageRecordItem(recipe_id=recipe_id, state=state,
                                         path=reviewed[key][0] if key in reviewed else drafts.get(key)))
        done, accepted, total = _stage_steps(stage, items, found, signed_steps.get(stage, set()), exceptions)
        stages.append(StageProgress(stage=stage, title=front.title, file=bundle.paths.display(path),
                                    state=_stage_state(items, done, len(accepted), total, backend), records=items,
                                    steps_done=done, steps_total=total, exceptions=accepted))
    named = [_exception_text(exceptions[step]) for stage in stages for step in stage.exceptions]
    if named:
        notes.append(f"owner-accepted exceptions (never passed; their stage counts as done, never plain signed): "
                     f"{'; '.join(named)}")
    current = next((s for s in stages if s.state not in DONE_STATES), None)
    flag = "SIMULATED " if backend == "sim" else ""
    if current is None:
        final = "rehearsed (a rehearsal signs nothing)" if any(s.state == "rehearsed" for s in stages) else \
            "signed or signed with exceptions" if named else "signed"
        message, steps = f"{flag}every bring-up stage is {final}", ["L10: hand the reviewed records over"]
        if named:
            message += f"; owner-accepted exceptions: {', '.join(s for stage in stages for s in stage.exceptions)}"
    elif current.state == "no_stage_file":
        message = f"{flag}next stage {current.stage} ({current.title}) has no stage file: not ready"
        steps = [(f"stop here: the stage file of {current.stage} is missing or unreadable (it is committed with "
                  "the repository: restore it with git, or ask the developer)")]
    else:
        message = (f"{flag}next stage {current.stage}: {current.title} ({current.state}, steps "
                   f"{current.steps_done}/{current.steps_total})")
        steps = [f"read {current.file} and work it from its preconditions"]
        if current.state == "review":
            steps = [f"the human reviews the drafts of {current.stage} and moves them to validation/hw/ (human only)"]
    if found.next_step is not None:
        steps.append(f"next step {found.next_step}: `uv run b1500 bringup next` shows it, `uv run b1500 bringup "
                     "done` records it")
    if found.deferred:
        notes.append(bringup_steps.deferred_text(found.deferred, found.excepted))
    if found.owed:
        steps.append(f"owed by the session of {', '.join(sorted(set(found.owed.values())))} (it ended with a break): "
                     f"{', '.join(found.owed)}; record them or the human waives them (`uv run b1500 bringup next`)")
    if backend == "sim":
        steps.append("simulator: a rehearsal; no record is ever drafted from simulator runs")
    return BringupStatus(ok=True, status="ok", backend=backend, simulated=backend == "sim", message=message,
                         next_steps=steps, stages=stages, next_stage=current.stage if current else None,
                         next_step=found.next_step, owed=list(found.owed), ledger=found.ledger,
                         reviewed=sorted(path for path, _record in reviewed.values()),
                         drafts=sorted(drafts.values()), notes=notes)
