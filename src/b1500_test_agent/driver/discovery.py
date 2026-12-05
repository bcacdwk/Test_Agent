"""Parsers for the identification, inventory, output-state and small state queries.

Formats from the B1500 Series Programming Guide, Edition 15 ("PG"; physical PDF pages of
``B1500A Programming Guide.pdf``):

- ``*IDN?`` (PDF 440, printed 4-122): ``manufacturer,model,0,revision``.
- ``UNT? [mode]`` (PDF 545, printed 4-227): ``[FrameModel,FrameRevision;]Slot1Model,Slot1Revision;...``. The manual
  prints no example; an empty slot is assumed to read ``0,0`` (model ``0``), to confirm with the raw probe capture.
- ``LOP?`` (PDF 446-447, printed 4-128 to 4-129): ``LOP`` and ten two-digit codes, one per slot (Table 4-26). ``00`` =
  no module or output switch OFF; any other code is ON. A two-slot module (HPSMU, HCSMU, HVSMU) reports ``00`` in its
  first slot and its status in the second. After ``CL`` every SMU and MFCMU slot reads ``00``; the table has no
  SPGU/WGFMU codes and reports per slot, not per subchannel (bring-up L1.A4 checks the idle slots on hardware).
- ``*LRN? 31`` (PDF 448, printed 4-130): ``;``-separated items, each a mnemonic and its comma-separated parameters,
  with or without the blank the syntax prints. TODO(verify)[L0.A7]: the exact response text (the probe capture holds
  ``*LRN? 31``).
- ``*LRN? 0`` (PDF 447, printed 4-129): the output switches, ``CN[chnum[,chnum ...]]`` (the channels whose switch is ON)
  or ``CL`` (none ON). ``parse_output_switches`` accepts ``CL`` and ``CN`` with at least one channel (surrounding
  whitespace and terminators stripped, an optional ``+`` per number, an optional blank after the mnemonic and around
  each comma); anything else, a bare ``CN`` too (``CL`` is the documented none-ON answer, so it says nothing sure), is
  "unrecognized" and enforces nothing (only the documented forms enforce). The simulator answers
  ``CN1,2`` (no blank). TODO(verify)[L0.A2, L1.A4]: the firmware's raw answer.
- One-integer state queries of the bring-up probe: ``ERMOD?`` (PDF 420-421), ``ERSSP? port`` (PDF 434), ``SPST?``
  (PDF 513-514), ``CORRST? chnum,corr`` (PDF 388) and ``ADJ? chnum,mode`` (PDF 356). A leading ``+`` is accepted (the
  lab firmware signs ``ERRX?`` codes, so it may sign these too). TODO(verify)[L0.A7, L7.A13]: raw captures.
- ASU state: ``*LRN? 62`` (PDF 451, printed 4-133) answers ``SAP chnum,path[;...]`` and ``*LRN? 63``
  ``SAR chnum,mode[;...]``, one item per SMU with an ASU. The manual does not say what a mainframe without an ASU
  answers; the parser takes an empty answer (or the bare mnemonic) as "no ASU". TODO(verify)[L0.P2, L1.A8]:
  ASU presence and raw captures.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from b1500_test_agent.driver import flex
from b1500_test_agent.driver.errors import FlexParseError
from b1500_test_agent.driver.flex import (
    ADJ_RESULTS,
    ASU_PATHS,
    ERMOD_MAX,
    ERMOD_Q,
    ERSSP_STATES,
    LOP_RESPONSE_PREFIX,
    LRN_ASU_1PA,
    LRN_ASU_PATH,
    LRN_AUTO_CALIBRATION,
    LRN_OUTPUTS_ALL_OFF,
    LRN_OUTPUTS_ON_PREFIX,
    LRN_SETTINGS,
    SAP_RESPONSE,
    SAR_DISABLE_1PA,
    SAR_ENABLE_1PA,
    SAR_RESPONSE,
    SPST_Q,
    SPST_STATES,
    lrn_q,
)
from b1500_test_agent.models.routing import SwitchState
from b1500_test_agent.models.station import (
    MODULE_TYPE_BY_MODEL,
    SMU_TYPES,
    ChannelOutput,
    Identity,
    InstalledModule,
    ModuleInventory,
    channel_slot,
)

SLOTS = 10
"""Number of module slots reported by ``UNT?`` and ``LOP?``."""

EMPTY_SLOT_MODEL = "0"
"""Model token of an empty slot in the ``UNT?`` answer (assumption; see the module docstring)."""

LOP_STATUS_CODES: dict[str, str] = {
    "00": "no module installed, or output switch OFF",
    "01": "SMU forces voltage, not in current compliance",
    "02": "SMU forces positive current, not in voltage compliance",
    "03": "SMU forces negative current, not in voltage compliance",
    "10": "not applicable",
    "11": "SMU reaches voltage compliance",
    "12": "SMU reaches positive current compliance",
    "13": "SMU reaches negative current compliance",
    "20": "SMU is oscillating",
    "30": "not applicable",
    "40": "MFCMU applies DC bias",
    "51": "MFCMU is in the NULL loop unbalance condition",
    "52": "MFCMU is in the IV amplifier saturation condition",
}
"""``LOP?`` status codes (PG Table 4-26, PDF 446)."""

OUTPUT_OFF_CODE = "00"

_LOP_RE = re.compile(rf"^{LOP_RESPONSE_PREFIX}\s?(?P<codes>\d{{2}}(?:,\d{{2}}){{{SLOTS - 1}}})$")
_LRN_ITEM_RE = re.compile(r"^(?P<mnemonic>\*?[A-Z]+)\s?(?P<params>[-+0-9.,Ee\s]*)$")

ENFORCED_SWITCH_TYPES: frozenset[str] = SMU_TYPES | {"HVSPGU"}
"""Module types whose ON output switch in a recognized ``*LRN? 0`` answer makes a cleanup unverified; WGFMU and
MFCMU channels are not judged by it."""

OutputSwitchForm = Literal["all_off", "channels_on", "unrecognized"]
"""What a ``*LRN? 0`` answer says: ``all_off`` (``CL``), ``channels_on`` (``CN`` with a list of at least one channel)
or ``unrecognized`` (any other text, a bare ``CN`` included)."""

LRN_OUTPUT_SWITCHES = flex.LRN_OUTPUT_SWITCHES
"""``*LRN?`` type 0, the output switches (PG p447 (4-129)); kept here for the callers that import it from discovery."""

_LRN0_RE = re.compile(rf"^{LRN_OUTPUTS_ON_PREFIX}\s?(?P<chans>\+?\d{{1,4}}(?:\s?,\s?\+?\d{{1,4}})*)$")
_SMALL_INT_RE = re.compile(r"^\+?(?P<value>\d{1,3})$")
_ASU_ITEM_RE = re.compile(r"^(?P<mnemonic>[A-Z]+)\s?\+?(?P<channel>\d{1,4}),\+?(?P<value>\d)$")


def parse_idn(text: str) -> Identity:
    """Parse ``*IDN?`` into ``Identity`` (vendor, model, serial field, firmware revision).

    Raises:
        FlexParseError: If the answer does not have exactly four comma-separated, non-empty fields.
    """
    stripped = text.strip()
    fields = [field.strip() for field in stripped.split(",")]
    if len(fields) != 4 or not fields[0] or not fields[1] or not fields[3]:
        raise FlexParseError(f"*IDN? answer is not 'manufacturer,model,0,revision': {text!r}", raw=text)
    return Identity(vendor=fields[0], model=fields[1], serial=fields[2], firmware=fields[3], raw=stripped)


def parse_unt(text: str, *, with_frame: bool = False) -> ModuleInventory:
    """Parse ``UNT?`` (``with_frame=False``, mode 0) or ``UNT? 1`` (``with_frame=True``) into ``ModuleInventory``.

    Empty slots (model ``0``) are left out; the frame entry of mode 1 is skipped.

    Raises:
        FlexParseError: If the answer does not list exactly ten slots (eleven entries with the frame) of
            ``model,revision`` pairs.
    """
    stripped = text.strip()
    entries = stripped.split(";")
    expected = SLOTS + (1 if with_frame else 0)
    if len(entries) != expected:
        raise FlexParseError(f"UNT? answer has {len(entries)} entries, expected {expected}: {text!r}", raw=text)
    modules: list[InstalledModule] = []
    for slot, entry in enumerate(entries[1:] if with_frame else entries, start=1):
        parts = [part.strip() for part in entry.split(",")]
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise FlexParseError(f"UNT? slot {slot} entry is not 'model,revision': {entry!r}", raw=text)
        model, revision = parts
        if model != EMPTY_SLOT_MODEL:
            modules.append(InstalledModule(slot=slot, model=model, revision=revision))
    return ModuleInventory(modules=modules, raw=stripped)


def parse_lop(text: str) -> dict[int, ChannelOutput]:
    """Parse ``LOP?`` into ``{slot: ChannelOutput}`` for slots 1-10 (the channel number of a one-slot module).

    ``output_on`` is ``False`` only for code ``00``; any other code, including codes the manual does not list, counts
    as ON so that verification fails safe.

    Raises:
        FlexParseError: If the answer is not ``LOP`` plus ten comma-separated two-digit codes.
    """
    stripped = text.strip()
    match = _LOP_RE.match(stripped)
    if match is None:
        raise FlexParseError(f"LOP? answer is not 'LOP' + ten two-digit codes: {text!r}", raw=text)
    codes = match.group("codes").split(",")
    return {
        slot: ChannelOutput(channel=slot, state=code, output_on=code != OUTPUT_OFF_CODE)
        for slot, code in enumerate(codes, start=1)
    }


def all_outputs_off(outputs: dict[int, ChannelOutput]) -> bool:
    """True when every reported slot is ``00`` (no module, or output switch OFF)."""
    return bool(outputs) and not any(output.output_on for output in outputs.values())


@dataclass(frozen=True)
class OutputSwitches:
    """A parsed ``*LRN? 0`` answer (PG p447 (4-129)).

    ``raw`` is the text exactly as given to the parser (the driver's query has already stripped it); ``form`` says
    which documented form it is; ``channels`` lists the channels whose output switch is ON in answer order: ``()`` for
    ``all_off``, at least one for ``channels_on``, ``None`` exactly when ``form`` is ``unrecognized``.
    """

    raw: str
    form: OutputSwitchForm
    channels: tuple[int, ...] | None

    def __post_init__(self) -> None:
        if (self.form == "unrecognized") != (self.channels is None) or (self.form == "all_off" and self.channels) or (
                self.form == "channels_on" and not self.channels):
            raise ValueError(f"inconsistent output switch answer: form {self.form}, channels {self.channels}")

    @property
    def recognized(self) -> bool:
        """``True`` for ``all_off`` and ``channels_on``: only these forms enforce anything."""
        return self.channels is not None


def parse_output_switches(text: str) -> OutputSwitches:
    """Parse a ``*LRN? 0`` answer (PG p447 (4-129)): ``CL`` (all off) or ``CN`` with a comma list of at least one
    channel number (the channels whose output switch is ON), after stripping surrounding whitespace and terminators.
    Never raises: any other text, a bare ``CN`` included, is returned with form ``unrecognized`` and
    ``channels=None``, and the caller falls back to its other checks."""
    stripped = text.strip()
    if stripped == LRN_OUTPUTS_ALL_OFF:
        return OutputSwitches(raw=text, form="all_off", channels=())
    match = _LRN0_RE.match(stripped)
    if match is None:
        return OutputSwitches(raw=text, form="unrecognized", channels=None)
    channels = tuple(int(part.strip().lstrip("+")) for part in match.group("chans").split(","))
    return OutputSwitches(raw=text, form="channels_on", channels=channels)


def switched_on_sources(channels: Iterable[int], inventory: ModuleInventory | None) -> list[int]:
    """The channels of ``channels`` (ON per ``*LRN? 0``) that sit on an SMU or an HV-SPGU (``ENFORCED_SWITCH_TYPES``).
    WGFMU and MFCMU channels are left out; a channel whose slot the inventory does not list (no inventory, the
    upper slot of a two-slot SMU, an unknown model) is kept, so that the check fails safe."""
    types = {} if inventory is None else {m.slot: MODULE_TYPE_BY_MODEL.get(m.model) for m in inventory.modules}
    kept = []
    for channel in channels:
        module_type = types.get(channel_slot(channel))
        if module_type is None or module_type in ENFORCED_SWITCH_TYPES:
            kept.append(channel)
    return kept


def parse_lrn_settings(text: str) -> dict[str, list[str]]:
    """Parse a ``*LRN?`` settings answer (type 31: ``TM...;AV...;CM...;FMT...[;MM...]``) into ``{mnemonic:
    [parameter, ...]}`` (parameters as text, blanks removed).

    Raises:
        FlexParseError: If an item is not a mnemonic followed by numeric parameters, or a mnemonic repeats.
    """
    stripped = text.strip()
    items = [item.strip() for item in stripped.split(";")]
    settings: dict[str, list[str]] = {}
    for item in items:
        match = _LRN_ITEM_RE.match(item)
        if match is None:
            raise FlexParseError(f"*LRN? item {item!r} is not a mnemonic with numeric parameters: {text!r}", raw=text)
        mnemonic = match.group("mnemonic")
        if mnemonic in settings:
            raise FlexParseError(f"*LRN? answer repeats {mnemonic}: {text!r}", raw=text)
        params = match.group("params").replace(" ", "")
        settings[mnemonic] = [p for p in params.split(",")] if params else []
    return settings


def parse_auto_calibration(text: str) -> bool:
    """The auto-calibration switch from a ``*LRN? 31`` answer: ``CM 1`` → ``True``, ``CM 0`` → ``False`` (PG PDF 379,
    448).

    Raises:
        FlexParseError: If the answer has no ``CM`` item or its mode is not 0 or 1.
    """
    settings = parse_lrn_settings(text)
    params = settings.get(LRN_AUTO_CALIBRATION)
    if params is None or len(params) != 1 or params[0].lstrip("+") not in ("0", "1"):
        raise FlexParseError(f"{lrn_q(LRN_SETTINGS)} answer has no '{LRN_AUTO_CALIBRATION} 0|1' item: {text!r}",
                             raw=text)
    return params[0].lstrip("+") == "1"


def _small_int(text: str, allowed: range | frozenset[int] | set[int], what: str) -> int:
    """One unsigned integer answer (optional ``+``) from ``allowed``; ``FlexParseError`` otherwise."""
    stripped = text.strip()
    match = _SMALL_INT_RE.match(stripped)
    value = int(match.group("value")) if match is not None else None
    if value is None or value not in allowed:
        raise FlexParseError(f"{what} answer is not one of {sorted(allowed)}: {text!r}", raw=text)
    return value


def parse_ermod(text: str) -> int:
    """``ERMOD?`` -> the sum of the enabled digital I/O control modes, 0 to 63 (PG PDF 421); bit value 1 is the
    16440A selector control mode (``flex.ERMOD_SELECTOR``).

    Raises:
        FlexParseError: If the answer is not an integer from 0 to 63.
    """
    return _small_int(text, range(ERMOD_MAX + 1), ERMOD_Q)


def parse_erssp(text: str) -> SwitchState:
    """``ERSSP? port`` -> the selector output state: ``open``, ``smu``, ``pgu`` or ``pgu_open`` (PG PDF 434).

    Raises:
        FlexParseError: If the answer is not 0, 1, 2 or 3.
    """
    return ERSSP_STATES[_small_int(text, set(ERSSP_STATES), "selector state (ERSSP?)")]


def parse_spst(text: str) -> bool:
    """``SPST?`` -> ``True`` while an SPGU pulse or ALWG sequence output is active (answer 1; PG PDF 513-514).

    Raises:
        FlexParseError: If the answer is not 0 or 1.
    """
    return _small_int(text, SPST_STATES, SPST_Q) == 1


def parse_corrst(text: str) -> bool:
    """``CORRST? chnum,corr`` -> ``True`` when the correction function is ON (answer 1; PG PDF 388).

    Raises:
        FlexParseError: If the answer is not 0 or 1.
    """
    return _small_int(text, {0, 1}, "correction state (CORRST?)") == 1


def parse_adj(text: str) -> int:
    """``ADJ? chnum,mode`` -> the phase compensation result code (PG PDF 356, ``flex.ADJ_RESULTS``): 0 completed,
    1 failed, 2 aborted, 3 not performed.

    Raises:
        FlexParseError: If the answer is not 0, 1, 2 or 3.
    """
    return _small_int(text, set(ADJ_RESULTS), "phase compensation result (ADJ?)")


def _asu_items(text: str, mnemonic: str, kind: int, allowed: set[int]) -> dict[int, int]:
    """``{channel: value}`` of a ``*LRN? 62|63`` answer (``<mnemonic> chnum,value`` items separated by ``;``)."""
    stripped = text.strip()
    if stripped in ("", mnemonic):
        return {}
    found: dict[int, int] = {}
    for item in (part.strip() for part in stripped.split(";")):
        match = _ASU_ITEM_RE.match(item)
        if match is None or match.group("mnemonic") != mnemonic:
            raise FlexParseError(f"{lrn_q(kind)} item {item!r} is not '{mnemonic} chnum,value': {text!r}", raw=text)
        channel, value = int(match.group("channel")), int(match.group("value"))
        channel = channel // 100 if channel > 10 and channel % 100 == 1 else channel
        if value not in allowed or channel in found:
            raise FlexParseError(f"{lrn_q(kind)} answer has a bad or repeated item {item!r}: {text!r}", raw=text)
        found[channel] = value
    return found


def parse_asu_paths(text: str) -> dict[int, SwitchState]:
    """``*LRN? 62`` -> ``{smu channel: "smu" | "cmu"}``, one entry per SMU with an ASU (path 0 = SMU, 1 = AUX, written
    ``cmu``; PG PDF 451, 505-506). An empty answer means no ASU (module docstring).

    Raises:
        FlexParseError: If an item is not ``SAP chnum,0|1`` or a channel repeats.
    """
    return {ch: ASU_PATHS[path] for ch, path in _asu_items(text, SAP_RESPONSE, LRN_ASU_PATH, set(ASU_PATHS)).items()}


def parse_asu_1pa(text: str) -> dict[int, bool]:
    """``*LRN? 63`` -> ``{smu channel: 1 pA auto ranging enabled}``, one entry per SMU with an ASU (``SAR`` mode 0 =
    enabled, 1 = disabled; PG PDF 451, 506).

    Raises:
        FlexParseError: If an item is not ``SAR chnum,0|1`` or a channel repeats.
    """
    items = _asu_items(text, SAR_RESPONSE, LRN_ASU_1PA, {SAR_ENABLE_1PA, SAR_DISABLE_1PA})
    return {ch: mode == SAR_ENABLE_1PA for ch, mode in items.items()}
