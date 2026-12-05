"""SMU current measurement ranging of the SMU kinds; a role chooses its range with settings (``$param`` allowed):

- ``irange`` (full scale in A): limited auto ranging never below that range (``RI ch,+code``); the range must exist on
  the role's SMU, and an ASU-only range (1 pA on an HRSMU, 1-100 pA on a B1511B MPSMU) needs a declared, present ASU
  (R-ASU-01 blocks the plan otherwise). A role that forces a voltage may not start above its compliance range. This
  is derived, not stated by the manual: limited auto "selects the minimum range that covers the measurement value"
  and never goes below the given range (PG p336 (4-18) NOTE), and a voltage-forcing SMU measures at most its
  compliance, so from a range above the compliance range it always selects that range, which Table 4-3 note b then
  covers as a fixed range above the compliance range: the SMU would measure on the compliance range (or on the
  coarser range with no gain), and the ``<role>_range`` label would name a range it may never use;
- ``asu_1pa`` (bool): the same with the 1 pA range (``RI ch,8``);
- ``ranges`` (``smu_spot`` only): a range survey such as the zero check, one group of measurements per entry on the
  smallest fixed range at or above it (``RI ch,-code``; ASU ranges only with a present ASU, so R-ASU-01 holds). No
  entry may need a range above the compliance range (the smallest range covering the role's current compliance):
  "If the fixed range greater than the compliance value is specified, the channel uses the compliance range" (PG
  p337 (4-19) Table 4-3 note b), so its rows would carry the label of a range never used.

Without any of them the SMU auto-ranges. Codes and full scales: PG Table 4-3 (PDF 337), ``RI`` PDF 501. Labels
(``range_label``) are the ``<role>_range`` column tokens: ``10pA`` fixed, ``1pA+`` limited auto from that range.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from b1500_test_agent.catalog.schema import CompileError, setting_value
from b1500_test_agent.driver.modules import RangeSpec, module_spec
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import StrictModel
from b1500_test_agent.models.measurement import Channel
from b1500_test_agent.models.plan import BoundChannel
from b1500_test_agent.models.recipe import RoleSpec
from b1500_test_agent.models.station import StationProfile
from b1500_test_agent.rules.builtin import measure_range_a

SURVEY_SETTING = "ranges"
"""Role-settings key of a range survey (``float_list`` of full scales in A; kind ``smu_spot``)."""

_UNITS = ((1e-12, "pA"), (1e-9, "nA"), (1e-6, "uA"), (1e-3, "mA"), (1.0, "A"))


class RangeSetting(StrictModel):
    """One ``RI`` setting of a measured role: channel, FLEX code (``+c`` limited auto, ``-c`` fixed) and label."""

    channel: Channel
    role: str
    code: int
    label: str


def range_label(full_scale: float, *, fixed: bool) -> str:
    """``10pA``, ``1nA``, ``100mA`` (fixed) or ``1pA+`` (limited auto from that range)."""
    for scale, unit in reversed(_UNITS):
        if full_scale >= scale * (1 - 1e-9):
            value = round(full_scale / scale, 6)
            text = f"{value:g}{unit}"
            return text if fixed else text + "+"
    raise ValueError(f"{full_scale!r} is not a current range")


def _number(value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        raise CompileError(f"{what} must be a positive full scale in A, got {value!r}")
    return float(value)


def _spec_ranges(bound: BoundChannel, name: str) -> tuple[str, tuple[RangeSpec, ...]]:
    try:
        spec = module_spec(bound.module_model or bound.module_type or "")
    except KeyError:
        raise CompileError(f"role {name}: channel {bound.channel} is not an SMU, so it has no current ranges") \
            from None
    return spec.module_type, tuple(r for r in spec.i_ranges if not r.pulse_only)


def compliance_range(ranges: Iterable[RangeSpec], icomp: float | None) -> RangeSpec | None:
    """The compliance range: the smallest of ``ranges`` covering ``|icomp|`` (PG p337 (4-19) Table 4-3 note b).
    ``None`` without a compliance (a role that forces current) or when no range covers it."""
    if icomp is None:
        return None
    covering = (r for r in sorted(ranges, key=lambda r: r.full_scale) if r.full_scale >= abs(icomp) * (1 - 1e-9))
    return next(covering, None)


def usable_ranges(ranges: Iterable[RangeSpec], station: StationProfile, channel: int) -> list[RangeSpec]:
    """``ranges`` without the ASU-only ones unless SMU ``channel`` has a declared, present ASU, smallest first."""
    return sorted((r for r in ranges if not r.requires_asu or has_present_asu(station, channel)),
                  key=lambda r: r.full_scale)


def limited_range(name: str, role: RoleSpec, params: dict[str, Quantity], bound: BoundChannel,
                  station: StationProfile, *, icomp: float | None) -> RangeSetting | None:
    """The ``RI ch,+code`` of a role with ``irange`` or ``asu_1pa`` (``None`` when it auto-ranges). ``icomp`` is
    the role's current compliance (A; ``None`` for a role that forces current, which measures on its output range,
    Table 4-3 note a). A range above the compliance range is refused. The manual states note b for a fixed range
    only; the refusal is derived from it: limited auto selects the minimum range covering the measured value and never
    goes below the given range (PG p336 (4-18) NOTE), and a voltage-forcing SMU measures at most its compliance, so
    from a range above the compliance range it always selects the given range, a fixed range above the compliance
    range in the terms of note b. The compliance range is found as in ``survey_ranges`` (ASU ranges only with a
    declared, present ASU)."""
    requested = measure_range_a(role, params)
    if requested is None or bound.channel is None:
        return None
    full_scale = _number(requested, f"{name} current range")
    module, ranges = _spec_ranges(bound, name)
    found = next((r for r in ranges if math.isclose(r.full_scale, full_scale, rel_tol=1e-9)), None)
    if found is None:
        available = ", ".join(range_label(r.full_scale, fixed=True) for r in ranges)
        raise CompileError(f"role {name}: a {module} has no {full_scale:g} A current range ({available})")
    limit = compliance_range(usable_ranges(ranges, station, bound.channel), icomp)
    if limit is not None and icomp is not None and found.full_scale > limit.full_scale * (1 + 1e-9):
        asked, cover = range_label(found.full_scale, fixed=True), range_label(limit.full_scale, fixed=True)
        raise CompileError(
            f"role {name}: irange {asked} lies above the {cover} compliance range of its {abs(icomp):g} A compliance. "
            f"An SMU forcing a voltage measures at most its compliance, so limited auto ranging from {asked} never "
            f"leaves {asked}, a fixed range above the compliance range, on which the SMU uses the compliance range "
            f"(derived from PG p336 (4-18) NOTE and PG p337 (4-19) Table 4-3 note b): lower irange to {cover} or "
            f"below, or raise the compliance")
    return RangeSetting(channel=bound.channel, role=name, code=found.code,
                        label=range_label(found.full_scale, fixed=False))


def has_present_asu(station: StationProfile, channel: int) -> bool:
    """True when the station declares an ASU on SMU ``channel`` and records it ``present: true``."""
    return any(s.kind == "asu" and s.present is True and any(p.index == channel for p in s.ports.values())
               for s in station.switches)


def survey_ranges(name: str, role: RoleSpec, params: dict[str, Quantity], bound: BoundChannel,
                  station: StationProfile, *, icomp: float | None) -> list[RangeSetting] | None:
    """The fixed ``RI ch,-code`` per entry of a role's ``ranges`` survey (``None`` without one): the smallest range
    of its SMU at or above each entry, ASU ranges only with a declared, present ASU. ``icomp`` is the role's current
    compliance (A; ``None`` for a role that forces current, which measures on its output range, Table 4-3 note a): an
    entry whose range lies above the compliance range is refused (PG p337 (4-19) Table 4-3 note b)."""
    if SURVEY_SETTING not in role.settings:
        return None
    listed = setting_value(role, SURVEY_SETTING, params)
    if not isinstance(listed, list) or not listed:
        raise CompileError(f"{name}.{SURVEY_SETTING} must be a non-empty list of full scales in A, got {listed!r}")
    if bound.channel is None:
        return None
    module, ranges = _spec_ranges(bound, name)
    usable = usable_ranges(ranges, station, bound.channel)
    compliance = compliance_range(usable, icomp)
    found: list[RangeSetting] = []
    for index, value in enumerate(listed):
        full_scale = _number(value, f"{name}.{SURVEY_SETTING}[{index}]")
        match = next((r for r in usable if r.full_scale >= full_scale * (1 - 1e-9)), None)
        if match is None:
            raise CompileError(f"role {name}: a {module} has no current range of {full_scale:g} A or above")
        if compliance is not None and icomp is not None and match.full_scale > compliance.full_scale * (1 + 1e-9):
            fixed, limit = range_label(match.full_scale, fixed=True), range_label(compliance.full_scale, fixed=True)
            raise CompileError(
                f"role {name}: {SURVEY_SETTING}[{index}] needs the {fixed} range, above the {limit} compliance range "
                f"of its {abs(icomp):g} A compliance; the SMU would measure on {limit} instead (PG p337 (4-19) "
                f"Table 4-3 note b): drop the entry or raise the compliance")
        found.append(RangeSetting(channel=bound.channel, role=name, code=-match.code,
                                  label=range_label(match.full_scale, fixed=True)))
    return found
