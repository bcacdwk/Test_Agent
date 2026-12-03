"""``b1500 bringup next | done | check``: the step sequence of ``steps.yaml`` walked against the step ledger.

Imports only ``service``, ``models``, ``ledger`` and ``verify``; ``station.py`` and ``records.py`` import this module.
Every verb runs like a tool call (``B1500Admin.call``: one ``tool_call`` audit event). ``next`` (read-only) shows the
next step: its text, expected values, pass rule, exact ``done`` line and abort route. ``done STEP`` is refused
(nothing written) for an unknown step, one the simulator does not rehearse, one out of order, missing evidence or
missing human words; otherwise the step is verified now and appended as ``pass`` or ``fail``. ``done STEP --waive``
records the human's waiver of an owed end step. ``check`` lists the gaps: a damaged ledger, owed end steps and the
required steps of its scope without a pass.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from b1500_test_agent.bringup.ledger import (
    State,
    append_entry,
    effective_kind,
    ledger_path,
    load_stage,
    load_steps,
    read_ledger,
    signed_steps,
    stage_items,
    stage_sections,
)
from b1500_test_agent.bringup.verify import (
    CONFIG_KEYS,
    DEFAULT_OUTCOMES,
    OBSERVE,
    VERIFIERS,
    Ctx,
    DoctorLines,
    Refused,
    StepArgs,
)
from b1500_test_agent.models.common import Backend
from b1500_test_agent.models.validation import (
    STAGES,
    HumanWords,
    LedgerActor,
    LedgerCheck,
    LedgerEntry,
    LedgerGap,
    NextStep,
    RecordStep,
    StageFrontmatter,
    StepDone,
    StepEvidence,
    StepsFile,
    StepSpec,
    StepView,
)
from b1500_test_agent.service import B1500Admin, B1500Service

# == views ============================================================================================================

RULES: dict[str, str] = {
    "run": "archived runs of {recipes} on this backend ({ids}): outcome {outcomes}, cleanup verified{lop}, files "
           "unchanged since the run, quality not untrusted",
    "probe": "the newest probe record (`uv run b1500 doctor --probe`) of this backend without a FAIL line",
    "config": "the human adopted {config}: `uv run b1500 config check` valid, the files in config/local equal to the "
              "file adopted",
    "proposal": "schema-valid {config} proposal file(s) under work/bringup/",
    "record": "draft records of this stage in work/bringup/records/ (`uv run b1500 bringup record`), result not fail",
    "capture": "fixture folders written by `uv run b1500 bringup capture` (work/bringup/fixtures/<run id or probe>), "
               "one per captured run or probe record; runs of {recipes}",
    "observation": "what was seen, as --observe KEY=VALUE",
    "hw_suite": "the JUnit file of `pytest -m hardware`: no failure or error, nothing skipped by the gate",
    "confirm": "the human's own words in chat, quoted, and their name",
    "review": "every record of the stage reviewed (reviewer, reviewed_on, result pass) in validation/hw/",
    "station": "station_status clean: no fault latched, no lock holder, no running run",
    "doctor": "`uv run b1500 doctor` without FAIL{must}",
    "ledger": "`uv run b1500 bringup check` without a gap",
    "refusal": "SIMULATED rehearsal: on hardware this step drafts records or captures fixtures; the simulator refuses "
               "both by design (say which the stage would draft; never write one by hand)",
}
REVIEW_TEXT = ("The human reviews the draft records of stage {stage} in work/bringup/records/ against the raw runs, "
               "fills reviewer and reviewed_on and moves each to the name in its header under validation/hw/ "
               "({keys}); fixtures go to tests/fixtures/hw/. The agent never does it.")
HUMAN_WORDS = '--human "<the human\'s own words>" --by <NAME>'
WAIVE_LINE = "uv run b1500 bringup done {step} --waive --human \"<the human's own words>\" --by <NAME>"
SIM_NOTE = ("SIMULATED rehearsal ledger: it never signs a hardware stage; on the lab PC the human creates config/local "
            "with backend visa at D7 (`uv run b1500 config init --visa`), so the hardware ledger holds every step")
DAMAGED = ("`uv run b1500 bringup check` shows the line; only the human fixes or removes it in the file (nothing is "
           "recorded until then)")


def takes_words(spec: StepSpec, kind: str) -> bool:
    """``spec`` records the human's own words: a human step, or a step the human's ``confirm`` verifies."""
    return spec.who == "human" or kind == "confirm"


def done_line(spec: StepSpec, kind: str) -> str:
    """The exact ``done`` command of ``spec`` with placeholders."""
    parts = ["uv run b1500 bringup done", spec.id]
    if kind == "run":
        parts += ["--run <RUN_ID>"] * max(1, len(spec.required_recipes))
    elif kind == "probe":
        parts.append("--probe latest")
    elif kind == "capture":
        parts += ([part for _ in range(max(1, len(spec.required_recipes)))
                   for part in ("--run <RUN_ID>", "--fixtures work/bringup/fixtures/<RUN_ID>")] if spec.recipes
                  else ["--probe latest", "--fixtures work/bringup/fixtures/<PROBE_NAME>"])
    elif kind == "config":
        parts += ["--draft <ADOPTED_FILE>" for item in spec.config if item in CONFIG_KEYS]
    elif kind == "proposal":
        parts += ["--draft work/bringup/<PROPOSAL>.yaml"] * len(spec.config)
    elif kind == "record":
        parts.append("--draft work/bringup/records/<DRAFT>.yaml")
    elif kind == "hw_suite":
        parts.append("--draft work/bringup/hw-<UTC>.xml")
    parts += [f"--observe {key}=<VALUE>" for key in (spec.keys if kind == spec.verify else [])]
    if takes_words(spec, kind):
        parts.append(HUMAN_WORDS)
    return " ".join(parts)


def rule_text(spec: StepSpec, kind: str, backend: Backend) -> str:
    text = RULES[kind].format(
        recipes=", ".join(spec.recipes) + (f" (optional: {', '.join(spec.optional)})" if spec.optional else ""),
        ids="H... hardware runs" if backend == "visa" else "S... simulator runs",
        outcomes=" or ".join(spec.outcomes or DEFAULT_OUTCOMES),
        lop=" with LOP? (and a passing positive control)" if backend == "visa" else "",
        config=", ".join(spec.config), must=f"; {', '.join(spec.must_pass)} PASS" if spec.must_pass else "")
    if kind in ("run", "capture"):
        text += "".join([f"; on pin map {spec.pin_map}" if spec.pin_map else "",
                         f"; with {', '.join(f'{k}={v}' for k, v in spec.params.items())}" if spec.params else "",
                         "".join(f"; at least one run ended {' or '.join(group)}" for group in spec.outcomes_required)])
    if kind == "run" and not spec.reuse:
        text += "; runs of their own (a run that is another step's evidence is refused)"
    if spec.keys and kind not in ("observation", "confirm", "refusal"):
        text += f"; plus --observe {', '.join(spec.keys)}"
    if spec.who == "human" and kind != "confirm":
        text += "; plus the human's own words and name"
    return text


def view(spec: StepSpec, kind: str, state: str, repo_root: Path, backend: Backend, *,
         last_reason: str | None = None) -> StepView:
    """The step as ``next`` and ``done`` show it."""
    expected: list[str] = []
    abort: list[str] = []
    text = spec.text or ""
    if spec.group in STAGES:
        path, front, _problem = load_stage(repo_root, spec.group)
        body = path.read_text(encoding="utf-8") if path.is_file() else ""
        sections = stage_sections(body)
        expected = [" | ".join(c.strip() for c in row.strip().strip("|").split("|")) for row in sections.get(4, [])
                    if row.startswith("|") and any(f"`{check}`" in row for check in spec.feeds)]
        abort = [line[2:].strip() for line in sections.get(5, []) if line.startswith("- ")]
        item = spec.id.split(".", 1)[1]
        if item == "R":
            keys = ", ".join(f"{k or 'stage-' + spec.group.lower()}" for k in front.record_keys()) if front else ""
            text = REVIEW_TEXT.format(stage=spec.group, keys=keys or "see the stage file, part 6")
        else:
            text = stage_items(body).get(item, spec.text or f"(item {item} is not in {path.name}: uv run b1500 dev "
                                                             "lint-skills)")
    return StepView(id=spec.id, group=spec.group, who=spec.who, verify=kind, state=state,  # type: ignore[arg-type]
                    text=text, expected=expected, rule=rule_text(spec, kind, backend), done=done_line(spec, kind),
                    abort=abort, on_fail=list(spec.on_fail), last_reason=last_reason)


def abort_steps(spec: StepSpec, reason: str) -> list[str]:
    runbooks = f" (runbooks {', '.join(spec.on_fail)})" if spec.on_fail else ""
    return [(f"stop: safe_shutdown(\"{spec.id} failed: {reason[:120]}\"), report what you saw and which criterion "
             "it hit"),
            f"load skill b1500-debug{runbooks}; never relax a criterion, tolerance or limit",
            "wait for the human; a latched fault is cleared only by the human (`uv run b1500 fault clear --by NAME`)",
            f"then record {spec.id} again with `uv run b1500 bringup done {spec.id} ...` (`uv run b1500 bringup next`)"]


def _now(service: B1500Service, now: datetime | None) -> datetime:
    return (now or service.executor.now()).astimezone(UTC)


def _flag(backend: Backend) -> str:
    return "SIMULATED " if backend == "sim" else ""


def _refused(result_type: Any, backend: Backend, message: str, steps: Sequence[str] = (), **extra: Any) -> Any:
    return result_type(ok=False, status="refused", error_code="invalid_input", backend=backend,
                       simulated=backend == "sim", message=message, next_steps=list(steps), **extra)


def end_line(steps: StepsFile, backend: Backend) -> str:
    """The ``done`` line of the first end step (the session ends with the end steps)."""
    first = next((s for s in steps.session_end if effective_kind(s, backend) is not None), None)
    return done_line(first, effective_kind(first, backend) or "") if first is not None else ""


def signed_of(bundle: Any, steps: StepsFile) -> frozenset[str]:
    """The steps reviewed records stand for on this ledger: the hardware ledger only."""
    return signed_steps(Path(bundle.paths.repo_root), steps) if bundle.backend == "visa" else frozenset()


def owed_text(state: State) -> str:
    """One line on the end steps earlier sessions owe (empty: none)."""
    if not state.owed:
        return ""
    sessions = ", ".join(sorted(set(state.owed.values())))
    first = next(iter(state.owed))
    return (f"owed: the session of {sessions} ended with a break, without {', '.join(state.owed)}: record them "
            f"(`uv run b1500 bringup done {first} ...`) or the human waives each (`{WAIVE_LINE.format(step=first)}`); "
            "`uv run b1500 bringup check` shows them as gaps until then")


# == next =============================================================================================================


def next_step(service: B1500Service, *, now: datetime | None = None) -> NextStep:
    """The next step to do (read-only)."""
    return B1500Admin(service).call("bringup_next", {}, NextStep, lambda bundle: _next(service, bundle, now))


def _next(service: B1500Service, bundle: Any, now: datetime | None) -> NextStep:
    backend: Backend = bundle.backend
    repo = Path(bundle.paths.repo_root)
    try:
        steps = load_steps(repo)
    except ValueError as exc:
        return _refused(NextStep, backend, f"no step sequence: {exc}")
    path = ledger_path(bundle)
    ledger = read_ledger(path)
    state = State(steps, backend, ledger.entries, _now(service, now), signed_of(bundle, steps))
    notes = [SIM_NOTE] if backend == "sim" else []
    shown = bundle.paths.display(path)
    common = {"backend": backend, "simulated": backend == "sim", "ledger": shown, "progress": state.progress()}
    if ledger.problems:
        return NextStep(ok=False, status="error", message=f"{_flag(backend)}the step ledger {shown} is damaged: "
                        f"{ledger.problems[0]}", next_steps=[DAMAGED], notes=notes, **common)
    spec, why = state.next()
    waiting = state.awaiting_review()
    if state.entries and state.session_start == len(state.entries) and not state.open_deployment():
        notes.append("a new session: " + ("the end steps the last session owes, then " if state.owed else "")
                     + "the start steps first, then the steps to confirm again")
    if state.owed:
        notes.append(owed_text(state))
    ending = end_line(steps, backend)
    if spec is None:
        message = f"{_flag(backend)}every required step is recorded" + (
            f"; awaiting review: {', '.join(waiting)}" if waiting else "")
        return NextStep(ok=True, status="ok", message=message, awaiting_review=waiting, owed=list(state.owed),
                        notes=notes, next_steps=[f"end the session: E1 first (`{ending}`)"] if waiting else [],
                        **common)
    kind = effective_kind(spec, backend)
    assert kind is not None
    last = state.latest.get(spec.id)
    shown_step = view(spec, kind, why, repo, backend,
                      last_reason=last.reason if last is not None and last.verdict == "fail" else None)
    head = {"failed": "stays on the failed step", "reconfirm": "confirm again after the break", "open": "next step",
            "owed": f"the session of {state.owed.get(spec.id, '?')} owes the end step"}
    message = f"{_flag(backend)}{head[why]} {spec.id} ({spec.group}, {spec.who}, verify {kind}): {shown_step.text}"
    next_steps = abort_steps(spec, shown_step.last_reason or "") if why == "failed" else []
    next_steps.append(f"record it: {shown_step.done}")
    if why == "owed":
        next_steps.append(f"or the human waives it: {WAIVE_LINE.format(step=spec.id)}")
    if spec.group not in ("D", "E"):
        next_steps.append(f"to end the session: E1 first (`{ending}`), then `uv run b1500 bringup next`")
    return NextStep(ok=True, status="ok", message=message[:1000], next_steps=next_steps, step=shown_step,
                    reconfirm=[s.id for s in state.reconfirm(state.position())], owed=list(state.owed),
                    awaiting_review=waiting, notes=notes, **common)


# == done =============================================================================================================


def done(service: B1500Service, step_id: str, args: StepArgs, *, actor: LedgerActor = "agent",
         doctor: Callable[[], DoctorLines] | None = None, now: datetime | None = None) -> StepDone:
    """Verify ``step_id`` now and append ``pass`` or ``fail`` to the ledger."""
    call: dict[str, Any] = {"step": step_id, "run_ids": list(args.runs), "run_id": args.runs[0] if args.runs else None,
                            "probe": args.probe, "drafts": list(args.drafts), "actor": actor}
    if args.waive:
        call["waive"] = True
    return B1500Admin(service).call("bringup_done", call, StepDone,
                                    lambda bundle: _done(service, bundle, step_id, args, actor, doctor, now))


def _observations(args: StepArgs, spec: StepSpec, kind: str, front: StageFrontmatter | None
                  ) -> tuple[dict[str, str], dict[str, float]]:
    """``--observe`` and ``--reference`` values (``Refused`` when malformed); the step's keys are required when it
    is verified its own way (not in a ``human_done`` or ``refusal`` rehearsal)."""
    observe: dict[str, str] = {}
    for item in args.observe:
        match = OBSERVE.match(item.strip())
        if match is None:
            raise Refused(f"--observe {item!r} is not KEY=VALUE (key: lower case, digits, _)")
        observe[match["key"]] = match["value"].strip()
    references: dict[str, float] = {}
    checks = {c.id for c in front.checks} if front is not None else set()
    for item in args.references:
        match = OBSERVE.match(item.strip())
        if match is None or match["key"] not in checks:
            raise Refused(f"--reference {item!r}: CHECK=VALUE with a check of stage {spec.group}"
                          + (f" ({', '.join(sorted(checks))})" if checks else " (this step has no stage)"))
        try:
            references[match["key"]] = float(match["value"])
        except ValueError:
            raise Refused(f"--reference {item!r}: {match['value']!r} is not a number") from None
    missing = [key for key in (spec.keys if kind == spec.verify else []) if not observe.get(key)]
    if missing:
        raise Refused(f"step {spec.id} needs --observe {' '.join(f'{k}=<VALUE>' for k in missing)}")
    return observe, references


def _words(args: StepArgs, spec: StepSpec, needed: bool) -> HumanWords | None:
    """The human's words (``Refused`` when needed or given and incomplete)."""
    quote, name = (args.human or "").strip(), (args.by or "").strip()
    if args.human is None and args.by is None and not needed:
        return None
    if not quote or not name:
        raise Refused(f"step {spec.id} records the human's own words: --human \"QUOTE\" --by NAME (quote what they "
                      "wrote in chat; never write it for them)")
    return HumanWords(quote=quote, by=name)


def _done(service: B1500Service, bundle: Any, step_id: str, args: StepArgs, actor: LedgerActor,
          doctor: Callable[[], DoctorLines] | None, now: datetime | None) -> StepDone:
    backend: Backend = bundle.backend
    repo = Path(bundle.paths.repo_root)
    try:
        steps = load_steps(repo)
    except ValueError as exc:
        return _refused(StepDone, backend, f"no step sequence: {exc}")
    path = ledger_path(bundle)
    shown = bundle.paths.display(path)
    ledger = read_ledger(path)
    if ledger.problems:
        return _refused(StepDone, backend, f"the step ledger {shown} is damaged: {ledger.problems[0]}; nothing "
                                           "recorded", [DAMAGED], ledger=shown)
    spec = steps.get(step_id)
    if spec is None:
        return _refused(StepDone, backend, f"unknown step {step_id!r} (D1.., R1.., E1.., <stage>.P<n>, <stage>.A<n>, "
                                           "<stage>.R; `uv run b1500 bringup next` names the next one)", ledger=shown)
    kind = effective_kind(spec, backend)
    if kind is None:
        return _refused(StepDone, backend, f"{step_id} is not rehearsed on the simulator (lab only); "
                                           "`uv run b1500 bringup next` skips it", ledger=shown)
    moment = _now(service, now)
    state = State(steps, backend, ledger.entries, moment, signed_of(bundle, steps))
    if args.waive:
        return _waive(bundle, state, spec, args, actor, shown)
    problem = state.order_problem(spec)
    if problem is not None:
        return _refused(StepDone, backend, f"{step_id} not recorded: {problem}", ledger=shown)
    front = load_stage(repo, spec.group)[1] if spec.group in STAGES else None
    try:
        observe, references = _observations(args, spec, kind, front)
        human = _words(args, spec, takes_words(spec, kind))
        ctx = Ctx(service, bundle, steps, spec, kind, args, doctor, gaps=partial(_gaps, service, bundle, moment),
                  entries=ledger.entries)
        verdict, reason = VERIFIERS[kind](ctx)
    except Refused as exc:
        return _refused(StepDone, backend, f"{step_id} not recorded: {exc}", ledger=shown)
    try:
        station = bundle.sha256("station")
    except KeyError:
        station = None
    evidence = StepEvidence(runs=ctx.ev.get("runs", []), probe=ctx.ev.get("probe"), drafts=ctx.ev.get("drafts", []),
                            fixtures=ctx.ev.get("fixtures", []), config=ctx.ev.get("config", []), observe=observe,
                            references=references, human=human, facts=ctx.ev.get("facts", []))
    fields = {"step": spec.id, "ts": moment, "backend": backend, "station": station, "actor": actor,
              "verify": kind, "evidence": evidence, "verdict": verdict, "reason": reason[:2000]}
    return _append(state, bundle, path, shown, fields)


def _waive(bundle: Any, state: State, spec: StepSpec, args: StepArgs, actor: LedgerActor, shown: str) -> StepDone:
    """The human waives an end step an earlier session owes, in their words; refused (nothing written) otherwise."""
    backend: Backend = bundle.backend

    def refused(why: str) -> StepDone:
        return _refused(StepDone, backend, f"{spec.id} not recorded: {why}", ledger=shown)

    if args.runs or args.probe or args.drafts or args.fixtures or args.observe or args.references:
        return refused("--waive takes only the human's words (--human \"QUOTE\" --by NAME), no evidence option")
    quote, name = (args.human or "").strip(), (args.by or "").strip()
    if not quote or not name:
        return refused("--waive records the human's own decision: --human \"QUOTE\" --by NAME (quote what they wrote "
                       "in chat; never write it for them)")
    if spec.id not in state.owed:
        return refused(f"only an end step an earlier session owes can be waived (owed now: "
                       f"{', '.join(state.owed) or 'none'})")
    day = state.owed[spec.id]
    fields = {"step": spec.id, "ts": state.now, "backend": backend, "verdict": "pass", "verify": "waiver",
              "actor": actor if actor == "human" else "human_via_agent",
              "evidence": StepEvidence(human=HumanWords(quote=quote, by=name), facts=[f"owed by the session of {day}"]),
              "reason": f"waived by {name}: owed by the session of {day} (it ended with a break); not verified"}
    return _append(state, bundle, ledger_path(bundle), shown, fields)


def _append(state: State, bundle: Any, path: Path, shown: str, fields: dict[str, Any]) -> StepDone:
    """Append the entry and report it with the next step."""
    backend: Backend = bundle.backend
    try:
        entry = append_entry(path, lambda seq: LedgerEntry(seq=seq, **fields))
    except (ValueError, TimeoutError) as exc:
        return _refused(StepDone, backend, f"{fields['step']} not recorded: {exc}", ledger=shown)
    after = State(state.steps, backend, [*state.entries, entry], state.now, state.signed)
    following, why = after.next()
    next_view = None
    if following is not None:
        kind = effective_kind(following, backend)
        assert kind is not None
        next_view = view(following, kind, why, Path(bundle.paths.repo_root), backend)
    flag = _flag(backend)
    if entry.verdict == "fail":
        spec = state.steps.get(entry.step)
        assert spec is not None
        message, next_steps = f"{flag}{entry.step} FAIL recorded: {entry.reason}", abort_steps(spec, entry.reason)
    else:
        message = f"{flag}{entry.step} pass ({entry.reason})"
        next_steps = [f"next: {next_view.id}: {next_view.done}"] if next_view else ["every required step recorded"]
    return StepDone(ok=entry.verdict == "pass", status="ok" if entry.verdict == "pass" else "error", backend=backend,
                    simulated=backend == "sim", message=message[:1000], next_steps=next_steps, ledger=shown,
                    recorded=True, entry=entry, next=next_view, notes=[SIM_NOTE] if backend == "sim" and entry.seq == 1
                    else [])


def _gaps(service: B1500Service, bundle: Any, moment: datetime) -> list[LedgerGap]:
    """The gaps ``check`` finds now (the ``ledger`` verifier)."""
    return _check(service, bundle, None, all_stages=False, now=moment).gaps


# == check ============================================================================================================


def check(service: B1500Service, stage: str | None = None, *, all_stages: bool = False,
          now: datetime | None = None) -> LedgerCheck:
    """The ledger's gaps in a scope; ``ok`` iff none."""
    return B1500Admin(service).call("bringup_check", {"stage": stage, "all": all_stages}, LedgerCheck,
                                    lambda bundle: _check(service, bundle, stage, all_stages=all_stages, now=now))


def _check(service: B1500Service, bundle: Any, stage: str | None, *, all_stages: bool,
           now: datetime | None = None) -> LedgerCheck:
    backend: Backend = bundle.backend
    try:
        steps = load_steps(Path(bundle.paths.repo_root))
    except ValueError as exc:
        return _refused(LedgerCheck, backend, f"no step sequence: {exc}")
    if stage is not None and stage not in steps.stages:
        return _refused(LedgerCheck, backend, f"unknown stage {stage!r}: {', '.join(steps.stages)}")
    path = ledger_path(bundle)
    ledger = read_ledger(path)
    state = State(steps, backend, ledger.entries, _now(service, now), signed_of(bundle, steps))
    gaps = [LedgerGap(step="-", reason=f"damaged: {p}: {DAMAGED}") for p in ledger.problems]
    notes = [f"{step_id}: no longer a step of steps.yaml (entry kept)" for step_id in state.latest
             if steps.get(step_id) is None]
    gaps += [LedgerGap(step=step, owed=True, reason=(
        f"owed by the session of {day} (it ended with a break, without this end step): record it (`uv run b1500 "
        f"bringup next` names it) or the human waives it (`{WAIVE_LINE.format(step=step)}`)"))
        for step, day in state.owed.items()]
    if stage is not None:
        scope, required = stage, [s for s in steps.stages[stage] if state.required(s)]
    elif all_stages:
        scope = "all"
        required = [s for s in [*steps.deployment, *(s for v in steps.stages.values() for s in v)]
                    if state.required(s)]
    else:  # everything before the next step passed by construction
        scope, required = "recorded", []
    signed_only = []
    for spec in required:
        entry = state.latest.get(spec.id)
        if (entry is None or entry.verdict != "pass") and spec.id in state.signed:
            signed_only.append(spec.id)
        elif entry is None:
            gaps.append(LedgerGap(step=spec.id, reason="no entry"))
        elif entry.verdict != "pass":
            gaps.append(LedgerGap(step=spec.id, reason=f"last entry failed: {entry.reason[:200]}"))
    if signed_only:
        notes.append(f"passed by reviewed records in validation/hw/ (no entry in this ledger): "
                     f"{', '.join(signed_only[:8])}{' ...' if len(signed_only) > 8 else ''}")
    position = state.position()
    if position is not None and scope == "recorded":
        ahead = [s.id for specs in steps.stages.values() for s in specs
                 if s.id in state.latest and not s.is_review and s.id != position.id
                 and state.order_index(s) > state.order_index(position)]
        if ahead:
            notes.append(f"recorded ahead of {position.id}: {', '.join(ahead[:8])}")
    shown = bundle.paths.display(path)
    message = (f"{_flag(backend)}ledger {shown}: {len(ledger.entries)} entries, "
               + (f"{len(gaps)} gap(s)" if gaps else "no gap") + f" (scope {scope})")
    return LedgerCheck(ok=not gaps, status="ok" if not gaps else "error", backend=backend,
                       simulated=backend == "sim", message=message, ledger=shown, scope=scope,
                       entries=len(ledger.entries), gaps=gaps, progress=state.progress(),
                       notes=notes + ([SIM_NOTE] if backend == "sim" else []),
                       next_steps=["record the missing steps (`uv run b1500 bringup next`)"] if gaps else [])


# == status and records ===============================================================================================


@dataclass
class Progress:
    """The ledger as ``b1500 bringup status`` and ``record`` read it."""

    steps: StepsFile
    ledger: str | None
    passed: set[str]
    required: dict[str, list[StepSpec]]
    next_step: str | None
    problems: list[str]
    entries: dict[str, LedgerEntry]
    owed: dict[str, str] = field(default_factory=dict)


def progress(service: B1500Service, bundle: Any, *, now: datetime | None = None) -> Progress:
    """Raises ``ValueError`` without a readable ``steps.yaml``."""
    steps = load_steps(Path(bundle.paths.repo_root))
    path = ledger_path(bundle)
    ledger = read_ledger(path)
    state = State(steps, bundle.backend, ledger.entries, _now(service, now), signed_of(bundle, steps))
    required = {stage: [s for s in specs if state.required(s)] for stage, specs in steps.stages.items()}
    passed = {step for step, e in state.latest.items() if e.verdict == "pass"}
    following, _why = state.next()
    return Progress(steps, bundle.paths.display(path) if path.is_file() else None, passed, required,
                    following.id if following else None,
                    [f"step ledger damaged: {p} (`uv run b1500 bringup check`)" for p in ledger.problems],
                    dict(state.latest), dict(state.owed))


def record_steps(service: B1500Service, bundle: Any, stage: str) -> tuple[list[RecordStep], list[str]]:
    """The ledger entries of ``stage`` a draft record embeds (latest per step, in sequence order) and the required
    steps of the stage that do not pass yet (those after the drafting left out)."""
    try:
        found = progress(service, bundle)
    except ValueError as exc:
        return [], [f"no steps of stage {stage}: {exc}"]
    if stage not in found.steps.stages:
        return [], [f"no steps of stage {stage} in steps.yaml"]
    out = [RecordStep(step=e.step, verify=e.verify, verdict=e.verdict, ts=e.ts, actor=e.actor,
                      evidence=e.evidence.summary()[:500])
           for s in found.steps.stages[stage] if (e := found.entries.get(s.id)) is not None]
    missing = [s.id for s in found.required[stage] if not s.after_drafting and s.id not in found.passed]
    return out, missing + [f"ledger: {p}" for p in found.problems]
