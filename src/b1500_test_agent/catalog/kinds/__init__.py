"""The measurement kinds; ``default_kinds()`` is the mapping the recipe registry loads against.

This module imports no kind: ``default_kinds`` imports them when called and importers name the kind module
(``catalog.kinds.smu_staircase``), so no import order between the kinds and ``catalog/blocks.py`` matters.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from b1500_test_agent.catalog.kinds.base import MeasurementKind


def default_kinds() -> dict[str, MeasurementKind]:
    """Every registered kind by id."""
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

    kinds: list[MeasurementKind] = [
        SmuStaircaseKind(), SmuSteppedKind(), SmuSamplingKind(), SystemKind(), SmuSpotKind(), StressMeasureKind(),
        CmuCorrectionKind(), SpguPulseKind(), SmuPulsedKind(), SmuSearchKind(), CmuMeasureKind(), PulseReadKind(),
        WgfmuWaveformKind(), SmuQscvKind()]
    return {kind.kind_id: kind for kind in kinds}
