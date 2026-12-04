"""What the WGFMU kinds share (``wgfmu_waveform`` and the WGFMU paths of ``pulse_read`` and ``stress_measure``): the
role binding, the SMU bias held around the WGFMU phase (WG Ex. 10 order: ``CN``, ``ERRX?`` gate, ``LOP?`` positive
control, guarded levels, ``ERRX?`` gate), the run folder's ``program.json`` and raw traces, the stored program and
the estimate constants.

Imports no kind module (the kinds import this one), so any kind module can be imported first.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, Protocol, TypeVar, runtime_checkable

import numpy as np
from pydantic import BaseModel

from b1500_test_agent.catalog import waveforms as wf
from b1500_test_agent.catalog.kinds._smu_common import BiasOutput, bias_command, drain_or_raise, force_bias
from b1500_test_agent.catalog.schema import CompiledKindPlan, CompileError, finite_number, load_program, setting_value
from b1500_test_agent.driver import flex
from b1500_test_agent.driver.wgfmu import WgfmuTrace
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.plan import (
    ChannelBinding,
    ChannelEnvelope,
    CompiledEnvelope,
    Estimate,
    PlanRecord,
    WaveformLimits,
)
from b1500_test_agent.models.recipe import Recipe, RoleSpec
from b1500_test_agent.models.routing import Route
from b1500_test_agent.models.run import ProgramEntry, RunProgram
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY, SourcePlan, WaveformProgram
from b1500_test_agent.models.station import StationProfile
from b1500_test_agent.rules.builtin import COMPLIANCE_SETTING, wgfmu_status_letter

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

M = TypeVar("M", bound=BaseModel)

PATH_KEY: Final = "path"
PATH: Final = "wgfmu"
"""``plan.program["path"]`` of the WGFMU path of ``pulse_read`` and ``stress_measure`` (their FLEX path has none)."""

WGFMU_FUNCTION: Final = "wgfmu"
SMU_FUNCTIONS: Final = frozenset({"bias_v", "ground"})
"""SMU role functions held around the WGFMU phase."""

CHECKPOINT_S: Final = 10.0
"""Sequencer time between two checkpoints inside one WGFMU execution (cancel latency is the 1 s poll)."""

SETUP_OVERHEAD_S: Final = 0.5
"""Estimated time of the library session (open, initialize, load, update, connect) and the SMU setup."""

RUN_OVERHEAD_S: Final = 0.5
"""Estimated host time of one WGFMU execution (load, update, connect, status polls; TODO(verify)[L8.A10, L9.A9])."""

READBACK_S_PER_VALUE: Final = 2e-6
"""Estimated readback time per stored value (100,000-value chunks; TODO(verify)[L8.A6]: the record's
``wgfmu_readback_s_per_value``)."""

OVERRANGE_FRACTION: Final = 1.0 - 1e-9
"""A reading at this fraction of its range's full scale or beyond is saturated (status ``V``; the WGFMU has no
compliance, WG p16 (1-4)). Whether a real WGFMU's point whose averaging window holds an over-range sample reads so is
TODO(verify)[L8.A12] (``wgfmu_overrange``; the simulator reads such a point at full scale)."""

SATURATED: Final = wgfmu_status_letter(range_overflow=True, error=False)
NORMAL: Final = wgfmu_status_letter(range_overflow=False, error=False)


def status(value: float, full_scale: float) -> str:
    """``SATURATED`` at the range's full scale (``OVERRANGE_FRACTION``), else ``NORMAL``."""
    return SATURATED if abs(value) >= full_scale * OVERRANGE_FRACTION else NORMAL


def is_wgfmu_plan(plan: PlanRecord) -> bool:
    """Whether ``plan`` holds a program of a WGFMU path."""
    return plan.program.get(PATH_KEY) == PATH


def stored_waveform(plan: PlanRecord, model: type[M], what: str) -> tuple[M, WaveformProgram, SourcePlan]:
    """The kind program, the waveform program and the source plan of ``plan``; ``CompileError`` without them."""
    program = load_program(plan, model, what)
    sources = SourcePlan.model_validate(plan.program.get(SOURCE_PLAN_KEY) or {})
    if sources.waveform is None:
        raise CompileError(f"plan {plan.plan_id} has no waveform program")
    return program, sources.waveform, sources


# -- compile ---------------------------------------------------------------------------------------------------------


def check_functions(kind_id: str, recipe: Recipe) -> None:
    """Refuse every role function besides ``wgfmu`` and the SMU bias functions."""
    other = sorted(f"{n} ({r.function})" for n, r in recipe.roles.items()
                   if r.function != WGFMU_FUNCTION and r.function not in SMU_FUNCTIONS)
    if other:
        raise CompileError(f"{kind_id} with WGFMU roles cannot execute role(s) {', '.join(other)}; it supports "
                           "wgfmu, bias_v and ground")


def wgfmu_roles(recipe: Recipe, params: Mapping[str, Quantity], binding: ChannelBinding,
                make: Callable[[str, RoleSpec, Mapping[str, Quantity], int], wf.WgRole]
                ) -> tuple[dict[str, tuple[wf.WgRole, RoleSpec]], list[Route], bool]:
    """The bound WGFMU roles (``make`` checks each), their RSU routes and whether every wanted role is bound (an
    optional role the pin map does not land is not wanted)."""
    roles: dict[str, tuple[wf.WgRole, RoleSpec]] = {}
    routes: list[Route] = []
    wanted = 0
    for name, spec in recipe.roles.items():
        if spec.function != WGFMU_FUNCTION:
            continue
        bound = binding.roles.get(name)
        if bound is None and spec.optional:
            continue
        wanted += 1
        if bound is not None and bound.via is not None:
            routes.append(bound.via)
        if bound is None or bound.channel is None:
            continue
        roles[name] = (make(name, spec, params, bound.channel), spec)
    return roles, routes, bool(wanted) and len(roles) == wanted


def unbound_plan(routes: Sequence[Route]) -> CompiledKindPlan:
    """The empty plan of a recipe whose roles are not all bound (R-PIN-01 blocks it)."""
    return CompiledKindPlan(envelope=CompiledEnvelope(channels={}, routes=frozenset(routes)),
                            estimate=Estimate(points=0, duration_s=0.0))


def smu_bias_roles(recipe: Recipe, params: Mapping[str, Quantity], binding: ChannelBinding
                   ) -> tuple[list[BiasOutput], dict[int, ChannelEnvelope]]:
    """The bound SMU roles: ``bias_v`` (``DV`` at ``v``) and ``ground`` (0 V), each with its required ``icomp``."""
    biases: list[BiasOutput] = []
    envelopes: dict[int, ChannelEnvelope] = {}
    for name, spec in recipe.roles.items():
        bound = binding.roles.get(name)
        if spec.function not in SMU_FUNCTIONS or bound is None or bound.channel is None:
            continue  # GNDU (nothing sent) or unbound: R-PIN-01 decides
        icomp = setting_value(spec, COMPLIANCE_SETTING, params)
        if icomp is None:
            raise CompileError(f"role {name}: an SMU {spec.function} role needs setting {COMPLIANCE_SETTING}")
        comp = finite_number(icomp, f"{name}.{COMPLIANCE_SETTING}")
        level = finite_number(setting_value(spec, "v", params, 0.0), f"{name}.v") if spec.function == "bias_v" else 0.0
        biases.append(BiasOutput(role=name, channel=bound.channel, level=level, comp=comp))
        envelopes[bound.channel] = ChannelEnvelope(role=name, max_abs_v=abs(level), max_abs_i=abs(comp),
                                                   function=spec.function, v_start=level, v_stop=level)
    return biases, envelopes


def limits(program: WaveformProgram, ch: int) -> WaveformLimits:
    """The ``WaveformLimits`` of channel ``ch`` (its longest pattern, values stored, output time)."""
    return WaveformLimits(max_vectors=max(1, wf.max_vectors(program, ch)), max_points=program.points(ch),
                          total_time_s=program.sequence_time_s(ch))


def route_phases(routes: Sequence[Route], station: StationProfile) -> tuple[list[Route], dict[str, list[Route]]]:
    """The RSU routes in order and their phases: ``waveform``, then ``rest`` (each switch's rest state)."""
    ordered = sorted(set(routes), key=Route.sort_key)
    if not ordered:
        return [], {}
    rest = [Route(switch=r.switch, output=r.output, state=switch.rest) for r in ordered
            if (switch := station.switch(r.switch)) is not None]
    return ordered, {"waveform": ordered, "rest": rest}


def bias_preview(biases: Sequence[BiasOutput]) -> list[str]:
    """The FLEX writes of the SMU bias (``CN``, ``DV``); the WGFMU library calls are no FLEX."""
    return [flex.cn([b.channel for b in biases]), *(bias_command(b) for b in biases)] if biases else []


# -- acquire ---------------------------------------------------------------------------------------------------------


@runtime_checkable
class WaveformArchive(Protocol):
    """What the WGFMU kinds need from the run handle (``archive.store.RunFolder``); a transaction without one (unit
    tests) archives nothing."""

    def save_wgfmu_raw(self, channel: int, time_s: np.ndarray, value: np.ndarray, *, offset: int = 0,
                       quantity: Literal["V", "I"] | None = None) -> str: ...

    def write_program(self, program: RunProgram) -> Path: ...


def write_program(tx: Transaction, plan: PlanRecord, kind_id: str, name: str, waveform: WaveformProgram,
                  channels: Sequence[int]) -> WaveformArchive | None:
    """``program.json`` (the waveform program and the plan's file records) before anything is sourced; returns the
    run folder (``None`` without one)."""
    run = tx.run if isinstance(tx.run, WaveformArchive) else None
    if run is not None:
        entry = ProgramEntry(source="wgfmu", channels=list(channels), spec=waveform.model_dump(mode="json"),
                             preview=waveform.preview())
        run.write_program(RunProgram(kind=kind_id, programs={name: entry}, files=dict(plan.files)))
    return run


def archive_traces(run: WaveformArchive | None, traces: Mapping[int, WgfmuTrace], offsets: dict[int, int]) -> int:
    """Each channel's values as its next ``raw/wgfmu-<ch>-<n>.npz`` (``offsets``: values saved before); returns the
    files written."""
    if run is None:
        return 0
    for ch, trace in sorted(traces.items()):
        run.save_wgfmu_raw(ch, trace.time_s, trace.value, offset=offsets.get(ch, 0), quantity=trace.quantity)
        offsets[ch] = offsets.get(ch, 0) + len(trace)
    return len(traces)


def smu_bias_on(tx: Transaction, biases: Sequence[BiasOutput], setup: Callable[[], None] | None = None) -> None:
    """The SMU bias inside the WGFMU phase in WG Ex. 10's order: ``CN``, ``ERRX?`` gate, ``LOP?`` positive control
    (hardware), the guarded levels, ``setup`` (e.g. the SMU read setup) and the ``ERRX?`` gate."""
    channels = [b.channel for b in biases]
    tx.driver.enable(channels)
    drain_or_raise(tx, "enabling the SMU bias")
    tx.mark("SMU bias outputs enabled")
    tx.lop_positive_control(channels)
    for bias in biases:
        force_bias(tx, bias)
    if setup is not None:
        setup()
    drain_or_raise(tx, "the SMU bias levels")


def every(step_s: float = CHECKPOINT_S) -> Callable[[float], bool]:
    """A test that is true once per ``step_s`` of elapsed sequencer time (the checkpoints during one execution)."""
    mark = [step_s]

    def due(elapsed: float) -> bool:
        if elapsed < mark[0]:
            return False
        mark[0] = (math.floor(elapsed / step_s) + 1) * step_s
        return True

    return due


def flagged(rows: Sequence[Mapping[str, object]], letters: frozenset[str]) -> tuple[str, Mapping[str, object] | None]:
    """The status ``letters`` the rows report (sorted, comma-joined) and the first row that reports one."""
    found = sorted({str(v) for row in rows for k, v in row.items() if k.endswith("_status") and str(v) in letters})
    first = next((row for row in rows for k, v in row.items() if k.endswith("_status") and str(v) in letters), None)
    return ",".join(found), first
