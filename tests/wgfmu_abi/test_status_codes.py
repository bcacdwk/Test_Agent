"""The sequencer status codes through the C binding (WG p149 (4-79) Table 4-17; ``WGFMU_getStatus``,
``WGFMU_getChannelStatus``, ``WGFMU_getMeasureValueSize``): the fake ABI over the simulated library under the
``wgfmu_status`` fault hands ``WgfmuDll`` 10001 (done, with the value count lagging) and 10004 (aborted) through
``int*`` out-parameters, and ``WgfmuDriver`` over the binding keeps polling after done and fails on aborted."""

from __future__ import annotations

import pytest

from b1500_test_agent.driver.guard import OutputGuard
from b1500_test_agent.driver.wgfmu import WgfmuDriver, WgfmuRunFailed
from b1500_test_agent.models.sim import WgfmuStatusFault
from b1500_test_agent.transport.wgfmu import api
from tests.safety.wgfmu_helpers import BOTTOM, TOP, program, wg_scenario
from tests.sim.test_wgfmu_rule_parity import WIDE_ENVELOPE
from tests.unit.rules_factory_v2 import lab_station
from tests.wgfmu_abi.conftest import Binding

pytestmark = pytest.mark.wgfmu

ADDRESS = "GPIB0::17::INSTR"


def run_driver(binding: Binding) -> WgfmuDriver:
    wg = WgfmuDriver(binding.st.wg, OutputGuard(WIDE_ENVELOPE, switches=lab_station().switches),
                     wait=lambda _s: None)
    binding.st.wg.open_session(ADDRESS)
    wg.load(program())
    return wg


def statuses(binding: Binding) -> list[str]:
    """The C status calls the binding made, in order."""
    return [c.name for c in binding.lib.calls if c.name in ("WGFMU_getStatus", "WGFMU_getMeasureValueSize")]


def test_done_with_a_late_count_crosses_the_binding_and_the_run_completes(bind) -> None:
    binding = bind(wg_scenario())
    binding.st.flex.inject(WgfmuStatusFault(status="done", polls=2, late_values=1))
    wg = run_driver(binding)
    block = wg.run()
    assert block.status == "completed" and block.polls == 3
    assert {ch: len(t) for ch, t in block.traces.items()} == {TOP: 4000, BOTTOM: 4000}
    assert statuses(binding)[:3] == ["WGFMU_getStatus", "WGFMU_getMeasureValueSize", "WGFMU_getStatus"]
    wg.safe_state()


def test_the_binding_reads_done_and_aborted_codes_and_the_lagging_count(bind) -> None:
    binding = bind(wg_scenario())
    binding.st.flex.inject(WgfmuStatusFault(status="done", polls=1, late_values=2))
    wg = run_driver(binding)
    binding.dll.update()
    for ch in (TOP, BOTTOM):
        wg.connect(ch)
    binding.dll.execute()
    binding.dll.wait_until_completed()
    assert binding.dll.channel_status(TOP)[0] == api.STATUS_DONE
    assert binding.dll.measure_value_size(TOP) == (3998, 4000)
    assert binding.dll.status()[0] == api.STATUS_COMPLETED
    assert binding.dll.measure_value_size(TOP) == (4000, 4000)
    binding.st.flex.inject(WgfmuStatusFault(status="aborted", polls=1))
    binding.dll.execute()
    assert [binding.dll.status()[0] for _ in range(2)] == [api.STATUS_ABORTED, api.STATUS_ABORT_COMPLETED]
    wg.safe_state()


def test_aborted_through_the_binding_fails_the_run(bind) -> None:
    binding = bind(wg_scenario())
    binding.st.flex.inject(WgfmuStatusFault(status="aborted"))
    wg = run_driver(binding)
    with pytest.raises(WgfmuRunFailed, match="ended aborted") as caught:
        wg.run()
    assert caught.value.status == "aborted" and "WGFMU_getMeasureValues" not in binding.lib.names()
    report = wg.safe_state()
    assert report.ok and set(report.disconnected) == {TOP, BOTTOM}
