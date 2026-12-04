"""``B1500Driver``: the internal "atom" API over a ``Transport``, a facade over one operations mixin per family.

``driver/ops/``: ``CoreOps`` (queries, state, data format, ``CN``, ``XE`` + read, on ``DriverBase``), ``SmuOps``
(integration, ranging, guarded ``DV``/``DI`` and the staircase sweeps ``WV``/``WI``/``WSV``/``WSI``/``WNX``),
``SamplingOps`` (time stamps, guarded ``MV``/``MI``, ``MM 10``), ``PulsedOps`` (guarded ``MM 3/4/5/27/28``: ``PT``,
``PV``/``PI``, ``PWV``/``PWI``, ``MCP*``), ``SearchOps`` (guarded ``MM 14/15/9``: ``LS*``/``LG*``, ``BS*``/``BG*``,
``BDV``/``BDT``/``BDM``), ``QscvOps`` (guarded ``MM 13``: ``QS*``, the ``QSZ 2`` offset), ``CmuOps`` (MFCMU signal,
``MM 17-26``, phase compensation, data correction, cleanup zeroing), ``SpguOps`` (guarded HV-SPGU PG/ALWG setup,
start, stop, polling) and ``SwitchOps`` (guarded selector, ASU and SCUU paths and their read-back).

Every command comes from ``driver/flex/`` and is written alone (never ``;``-joined). Source operations refuse without
an ``OutputGuard`` and check every channel and value against it before the first byte is written. Cleanup order
(``AB`` -> ``DZ`` -> ``CL`` -> ``ERRX?`` drain -> verify) belongs to ``session/cleanup.py``. The setup models and
ADC code tables are re-exported here, so callers import the driver API from one module.
"""

from __future__ import annotations

from b1500_test_agent.driver.ops.cmu import (
    PHASE_COMPENSATION_TIMEOUT_S,
    AcLevelSweepSetup,
    CfSweepSetup,
    CmuBlock,
    CmuOps,
    CmuSignal,
    CmuSweepTiming,
    CtSamplingSetup,
    CvSweepSetup,
    PulsedCvSweepSetup,
    PulsedSpotCSetup,
)
from b1500_test_agent.driver.ops.core import CoreOps, RawBlock
from b1500_test_agent.driver.ops.pulsed import PulsedOps, PulsedSetup, PulseSource
from b1500_test_agent.driver.ops.qscv import QscvOps, QscvSetup, QscvSource
from b1500_test_agent.driver.ops.sampling import SamplingOps, SamplingSetup, SamplingSource
from b1500_test_agent.driver.ops.search import (
    QuasiPulseSetup,
    SearchMonitor,
    SearchOps,
    SearchSetup,
    SearchSource,
    SyncSource,
)
from b1500_test_agent.driver.ops.smu import ADC_MODE_CODES, ADC_TYPE_CODES, SmuOps, StaircaseSetup, SweepSource
from b1500_test_agent.driver.ops.spgu import SpguOps
from b1500_test_agent.driver.ops.switch import SwitchOps

__all__ = [
    "ADC_MODE_CODES", "ADC_TYPE_CODES", "PHASE_COMPENSATION_TIMEOUT_S", "AcLevelSweepSetup", "B1500Driver",
    "CfSweepSetup", "CmuBlock", "CmuSignal", "CmuSweepTiming", "CtSamplingSetup", "CvSweepSetup", "PulseSource",
    "PulsedCvSweepSetup", "PulsedSetup", "PulsedSpotCSetup", "QscvSetup", "QscvSource", "QuasiPulseSetup",
    "RawBlock", "SamplingSetup", "SamplingSource", "SearchMonitor", "SearchSetup", "SearchSource", "StaircaseSetup",
    "SweepSource", "SyncSource",
]


class B1500Driver(CoreOps, SmuOps, SamplingOps, PulsedOps, SearchOps, QscvOps, CmuOps, SpguOps, SwitchOps):
    """FLEX driver of one B1500A. ``guard`` is required for every source operation."""
