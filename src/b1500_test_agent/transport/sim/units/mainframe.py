"""Mainframe unit of the simulator: the settings that outlive a transaction as one ``SimMainframe``
(``transport/sim/state.py``): ``export_mainframe``/``import_mainframe`` for the mainframe file that every process and
every scenario of a data folder (or of a visa-loop resource) shares, and ``_leave_settings`` for the
``dirty_mainframe`` fault (what another program left behind, applied when the fault becomes active).

``MainframeUnit`` is a mixin of ``SimInstrument`` (``transport/sim/instrument.py``): it reads and writes the settings
the other units keep (``CoreUnit``: data format, time stamps, A/D converters, ADC zero, trigger mode; ``SmuUnit``:
filter, series resistor, ranging mode, wait times, parallel measurement, response mode) and has no FLEX handler of its
own.
"""

from __future__ import annotations

from b1500_test_agent.transport.sim import flex
from b1500_test_agent.transport.sim.state import SimMainframe
from b1500_test_agent.transport.sim.units.smu import SERIES_RESISTOR_TYPES


class MainframeUnit:
    """The mainframe settings of ``SimInstrument`` as one model (see the module docstring)."""

    def _leave_settings(self) -> None:
        """Apply the ``dirty_mainframe`` faults that became active: the settings another program left behind."""
        for dirty in self.faults.take_dirty_mainframes():
            smus = [ch for ch in self.installed_channels() if self._is_smu(ch)]
            self._fmt, self._fmt_mode, self._tsc = dirty.fmt, dirty.fmt_mode, dirty.time_stamp
            self._ait.update({adc: (mode, n) for adc, (mode, n) in dirty.ait.items()})
            if dirty.adc is not None:
                high_resolution = {ch for ch in smus if self._channel_type(ch) in flex.HIGH_RESOLUTION_ADC_TYPES}
                self._adc.update({ch: dirty.adc for ch in smus if dirty.adc == 0 or ch in high_resolution})
            self._adc_zero = self._adc_zero or dirty.adc_zero
            self._filter.update({ch: True for ch in smus if dirty.filter})
            self._series_r.update({ch: True for ch in smus if dirty.series_resistor and not self._has_asu(ch)
                                   and self._channel_type(ch) in SERIES_RESISTOR_TYPES})
            if dirty.range_mode is not None:
                self._rm.update({ch: (dirty.range_mode, 50) for ch in smus})
            if dirty.wait_n is not None:
                self._wat.update({kind: (dirty.wait_n, 0.0) for kind in (1, 2, 3)})
            self._pad = self._pad or dirty.parallel
            self._tm = dirty.trigger_mode
            self._hss = self._hss or dirty.fast_response

    def _layout(self) -> list[str]:
        """The installed modules as the mainframe file names them (``"<slot>:<model>"``, ``+asu``)."""
        slots = sorted(self._slots().items())
        return [f"{slot}:{module.model}{'+asu' if module.asu else ''}" for slot, module in slots]

    def export_mainframe(self) -> SimMainframe:
        """The settings that outlive a transaction (``SimMainframe``; per-channel entries at their initial value left
        out)."""
        return SimMainframe(
            layout=self._layout(), fmt=self._fmt, fmt_mode=self._fmt_mode, time_stamp=self._tsc,
            adc={ch: adc for ch, adc in sorted(self._adc.items()) if adc != 0},
            ait={adc: (mode, float(n)) for adc, (mode, n) in sorted(self._ait.items())}, adc_zero=self._adc_zero,
            filter={ch: True for ch, on in sorted(self._filter.items()) if on},
            series_resistor={ch: True for ch, on in sorted(self._series_r.items()) if on},
            range_mode={ch: rm for ch, rm in sorted(self._rm.items()) if rm != (1, 50)},
            wait_times={kind: wait for kind, wait in sorted(self._wat.items()) if wait != (1.0, 0.0)},
            parallel=self._pad, trigger_mode=self._tm, fast_response=self._hss)

    def import_mainframe(self, mainframe: SimMainframe) -> bool:
        """Take over ``mainframe`` (another process saved it); ``False`` and nothing changed when it belongs to another
        module layout (a module change needs a power cycle, after which the initial settings hold)."""
        if mainframe.layout != self._layout():
            return False
        self._fmt, self._fmt_mode, self._tsc = mainframe.fmt, mainframe.fmt_mode, mainframe.time_stamp
        self._adc = dict(mainframe.adc)
        self._ait = {adc: (mode, n) for adc, (mode, n) in mainframe.ait.items()}
        self._adc_zero = mainframe.adc_zero
        self._filter = dict(mainframe.filter)
        self._series_r = dict(mainframe.series_resistor)
        self._rm = dict(mainframe.range_mode)
        self._wat = dict(mainframe.wait_times)
        self._pad, self._tm, self._hss = mainframe.parallel, mainframe.trigger_mode, mainframe.fast_response
        return True
