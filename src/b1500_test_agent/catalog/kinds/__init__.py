"""Measurement kinds (blueprint 2.6, v2 2.7): ``smu_staircase``, ``smu_stepped``, ``smu_sampling``, ``smu_spot``,
``smu_pulsed`` and ``smu_search`` (sim + visa; WP7.5), ``cmu_correction`` (sim + visa; WP8.2), ``cmu_measure`` (sim +
visa; WP8.3), the composite ``stress_measure`` (sim + visa; built from ``catalog/blocks.py``), ``system`` (sim +
visa), ``spgu_pulse`` (sim + visa; its ``route_only`` mode since WP9.2, the ``pg``/``alwg`` pulse modes since WP9.3),
the composite ``pulse_read`` (sim + visa, WP9.4; HV-SPGU and SMU pulse sources, built from ``catalog/blocks.py`` and
``catalog/kinds/pulse_sources.py``), ``wgfmu_waveform`` (sim + visa; WP10.4) and ``smu_qscv`` (sim + visa; WP8.5):
the 14 kinds of blueprint v2 2.7, every one with a code path on both backends (WP11.2 removed the declared-only
``UnimplementedKind``). ``default_kinds()`` is the mapping the recipe registry loads against.

This package module imports no kind: ``default_kinds`` imports them when called, and importers name the module
(``catalog.kinds.smu_staircase``). An eager import here made every kind module load all the others first, a cycle
with ``catalog/blocks.py`` (the composite kinds build on it, and it builds on the SMU kinds) that worked only in one
hand-kept order."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from b1500_test_agent.catalog.kinds.base import MeasurementKind


def default_kinds() -> dict[str, MeasurementKind]:
    """Every registered kind by id (blueprint v2 2.7: 14 kinds)."""
    from b1500_test_agent.catalog.kinds.cmu_correction import CmuCorrectionKind
    from b1500_test_agent.catalog.kinds.cmu_measure import CmuMeasureKind
    from b1500_test_agent.catalog.kinds.pulse_read import PulseReadKind
    from b1500_test_agent.catalog.kinds.smu_pulsed import SmuPulsedKind
    from b1500_test_agent.catalog.kinds.smu_qscv import SmuQscvKind
    from b1500_test_agent.catalog.kinds.smu_sampling import SmuSamplingKind
    from b1500_test_agent.catalog.kinds.smu_search import SmuSearchKind
    from b1500_test_agent.catalog.kinds.smu_spot import SmuSpotKind
    from b1500_test_agent.catalog.kinds.smu_staircase import SmuStaircaseKind
    from b1500_test_agent.catalog.kinds.smu_stepped import SmuSteppedKind
    from b1500_test_agent.catalog.kinds.spgu_pulse import SpguPulseKind
    from b1500_test_agent.catalog.kinds.stress_measure import StressMeasureKind
    from b1500_test_agent.catalog.kinds.system import SystemKind
    from b1500_test_agent.catalog.kinds.wgfmu_waveform import WgfmuWaveformKind

    kinds: dict[str, MeasurementKind] = {}
    for kind in (SmuStaircaseKind(), SmuSteppedKind(), SmuSamplingKind(), SystemKind(), SmuSpotKind(),
                 StressMeasureKind(), CmuCorrectionKind(), SpguPulseKind(), SmuPulsedKind(), SmuSearchKind(),
                 CmuMeasureKind(), PulseReadKind(), WgfmuWaveformKind(), SmuQscvKind()):
        kinds[kind.kind_id] = kind
    return kinds
