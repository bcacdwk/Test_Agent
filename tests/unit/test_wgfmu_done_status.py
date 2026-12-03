"""The sequencer statuses ``done`` and ``aborted`` (WG p149 (4-79) Table 4-17): 10001 "all sequences are just
completed" is not "all data is ready to read" (10000), so ``WgfmuDriver.run`` keeps polling after ``done`` until
``completed`` or every value is counted (WG p111 (4-41): read once ``complete == total``), bounded by the hung-run
limit; 10004 "just aborted" (an abort the host did not send) fails the run, and the phase exit leaves the WGFMU safe.

The simulator emits both only under the ``wgfmu_status`` fault (``models.sim.WgfmuStatusFault``); a scripted library
(``Scripted``, any ``WgfmuApi``) shows the driver's handling does not depend on the simulator. The C binding's side
is ``tests/wgfmu_abi/test_status_codes.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.driver.guard import OutputGuard
from b1500_test_agent.driver.wgfmu import (
    MIN_POLL_S,
    POLL_S,
    RUN_MARGIN_FRACTION,
    RUN_MARGIN_S,
    WgfmuDriver,
    WgfmuRunFailed,
    WgfmuRunTimeout,
)
from b1500_test_agent.models.sim import WgfmuStatusFault
from b1500_test_agent.transport.wgfmu.api import (
    STATUS_ABORT_COMPLETED,
    STATUS_ABORTED,
    STATUS_COMPLETED,
    STATUS_DONE,
    STATUS_RUNNING,
)
from tests.support.plans import lab_station
from tests.support.wgfmu_harness import (
    ADDRESS,
    BOTTOM,
    TOP,
    Station,
    assert_wgfmu_invariant,
    body,
    make_wg_harness,
    program,
    station,
    wait_done,
    wg_scenario,
)

pytestmark = pytest.mark.wgfmu

VALUES = 4000
"""Values each channel of ``wgfmu_harness.program()`` stores (10 x 400)."""


class Scripted:
    """A library whose ``status`` answers follow ``codes`` once the run ends (then ``completed``) and whose value
    count lags by ``late`` while the last answer was ``done``; every other call goes to the simulated library."""

    def __init__(self, inner: Any, codes: list[int], late: int) -> None:
        self.inner = inner
        self.codes = list(codes)
        self.late = late
        self.last: int | None = None
        self.calls: list[tuple[str, Any]] = []

    def status(self) -> tuple[int, float, float]:
        code, elapsed, total = self.inner.status()
        if code == STATUS_COMPLETED and self.codes:
            code = self.codes.pop(0)
        self.last = code
        self.calls.append(("status", code))
        return code, elapsed, total

    def measure_value_size(self, ch: int) -> tuple[int, int]:
        measured, total = self.inner.measure_value_size(ch)
        if self.last == STATUS_DONE:
            measured = max(0, measured - self.late)
        self.calls.append(("measure_value_size", (measured, total)))
        return measured, total

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


@pytest.fixture
def st() -> Iterator[Station]:
    s = station(wg_scenario())
    s.wg.open_session(ADDRESS)
    yield s
    s.wg.close_session()


def driver(api: Any, waits: list[float] | None = None) -> WgfmuDriver:
    from tests.support.wgfmu_harness import WIDE_ENVELOPE

    return WgfmuDriver(api, OutputGuard(WIDE_ENVELOPE, switches=lab_station().switches),
                       wait=(waits.append if waits is not None else (lambda _s: None)))


# -- the driver -------------------------------------------------------------------------------------------------------


def test_done_then_completed_with_a_late_count_reads_every_value_on_any_library(st: Station) -> None:
    """Review finding R3-3 on a library that is not the simulator's fault: ``done`` twice with the last value of
    each channel still uncounted, then ``completed``."""
    api = Scripted(st.wg, [STATUS_DONE, STATUS_DONE], late=1)
    wg = driver(api)
    wg.load(program())
    block = wg.run()
    assert block.status == "completed" and block.polls == 3
    assert {ch: len(t) for ch, t in block.traces.items()} == {TOP: VALUES, BOTTOM: VALUES}
    codes = [value for name, value in api.calls if name == "status"]
    assert codes == [STATUS_DONE, STATUS_DONE, STATUS_COMPLETED]
    counted = [value for name, value in api.calls if name == "measure_value_size"]
    assert counted[0] == (VALUES - 1, VALUES)  # after the first done: not ready, so no read yet
    wg.safe_state()


def test_done_then_completed_with_a_late_count_on_the_simulator(st: Station) -> None:
    st.flex.inject(WgfmuStatusFault(status="done", polls=2, late_values=1))
    calls: list[tuple[str, Any]] = []
    api = Scripted(st.wg, [], late=0)
    api.calls = calls
    wg = driver(api)
    wg.load(program())
    block = wg.run()
    assert block.status == "completed" and block.polls == 3
    assert {ch: len(t) for ch, t in block.traces.items()} == {TOP: VALUES, BOTTOM: VALUES}
    assert [v for name, v in calls if name == "status"] == [STATUS_DONE, STATUS_DONE, STATUS_COMPLETED]
    assert [v for name, v in calls if name == "measure_value_size"][:2] == [(VALUES - 1, VALUES)] * 2
    wg.safe_state()


def test_done_with_every_value_counted_is_read_at_once(st: Station) -> None:
    api = Scripted(st.wg, [STATUS_DONE] * 50, late=0)
    wg = driver(api)
    wg.load(program())
    block = wg.run()
    assert block.status == "done" and block.polls == 1  # complete == total for both channels: ready to read
    assert {ch: len(t) for ch, t in block.traces.items()} == {TOP: VALUES, BOTTOM: VALUES}
    wg.safe_state()


def test_done_that_never_counts_its_values_is_a_hung_run_with_bounded_backed_off_polls(st: Station) -> None:
    api = Scripted(st.wg, [STATUS_DONE] * 10_000, late=1)
    waits: list[float] = []
    wg = driver(api, waits)
    wg.load(program())
    with pytest.raises(WgfmuRunTimeout, match="reports done with values still uncounted") as caught:
        wg.run()
    assert caught.value.status == "done"
    limit = program().total_time_s() * (1 + RUN_MARGIN_FRACTION) + RUN_MARGIN_S
    assert limit < sum(waits) <= limit + POLL_S
    assert waits[0] == MIN_POLL_S and waits[1] == 2 * MIN_POLL_S and max(waits) == POLL_S  # doubling, capped
    assert len(waits) < 40  # not a busy loop at 1 ms for ten seconds
    wg.safe_state()


@pytest.mark.parametrize("code", [STATUS_ABORTED, STATUS_ABORT_COMPLETED])
def test_an_abort_the_host_did_not_send_fails_the_run(st: Station, code: int) -> None:
    api = Scripted(st.wg, [code], late=0)
    wg = driver(api)
    wg.load(program())
    with pytest.raises(WgfmuRunFailed) as caught:
        wg.run()
    assert not isinstance(caught.value, WgfmuRunTimeout)
    assert caught.value.status == {STATUS_ABORTED: "aborted", STATUS_ABORT_COMPLETED: "abort_completed"}[code]
    wg.safe_state()


def test_running_keeps_polling_as_before(st: Station) -> None:
    api = Scripted(st.wg, [STATUS_RUNNING, STATUS_RUNNING], late=0)
    wg = driver(api)
    wg.load(program())
    assert wg.run().polls == 3


# -- the simulated library under the wgfmu_status fault ---------------------------------------------------------------


def started(st: Station, fault: WgfmuStatusFault) -> None:
    """``program()`` loaded, connected and executed on the bare simulated library with ``fault`` injected."""
    st.flex.inject(fault)
    wg = driver(st.wg)
    wg.load(program())
    st.wg.update()
    for ch in (TOP, BOTTOM):
        wg.connect(ch)
    st.wg.execute()


def test_the_simulator_reports_done_with_a_lagging_count_then_completed(st: Station) -> None:
    started(st, WgfmuStatusFault(status="done", polls=2, late_values=3))
    st.flex.instrument.advance(1e-3)  # the sequencers have ended (no poll yet)
    assert st.sim.status()[0] == STATUS_DONE
    assert st.sim.measure_value_size(TOP) == (VALUES - 3, VALUES)
    assert st.sim.status()[0] == STATUS_DONE
    assert st.sim.measure_value_size(BOTTOM) == (VALUES - 3, VALUES)
    assert st.sim.status()[0] == STATUS_COMPLETED  # the polls are used up: completed, every value counted
    assert st.sim.measure_value_size(TOP) == st.sim.measure_value_size(BOTTOM) == (VALUES, VALUES)
    st.sim.execute()  # one-shot: the next run goes straight to completed
    wait_done(st.sim)
    assert st.sim.status()[0] == STATUS_COMPLETED


def test_the_simulator_aborts_a_run_right_after_its_start(st: Station) -> None:
    started(st, WgfmuStatusFault(status="aborted", polls=2))
    assert [st.sim.status()[0] for _ in range(3)] == [STATUS_ABORTED, STATUS_ABORTED, STATUS_ABORT_COMPLETED]
    assert st.sim.measure_value_size(TOP) == (0, VALUES)
    assert not any(s.running for s in st.flex.instrument.state.wgfmu.values())


# -- a transaction: the run completes, or fails with the WGFMU left safe ----------------------------------------------


def test_a_transaction_run_completes_after_done_with_a_late_count(tmp_path: Path) -> None:
    h = make_wg_harness(tmp_path)
    h.sim.inject(WgfmuStatusFault(status="done", polls=3, late_values=2))
    with h.transaction() as tx:
        block = body(tx, h)
    assert block is not None and block.status == "completed"
    assert {ch: len(t) for ch, t in block.traces.items()} == {TOP: VALUES, BOTTOM: VALUES}
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state"
    names = h.spy.names()
    assert names.count("status") == 4 and names.index("measure_values") > max(
        i for i, n in enumerate(names) if n == "status")
    assert_wgfmu_invariant(h, tx)


def test_a_transaction_run_that_ends_aborted_fails_with_the_wgfmu_safe(tmp_path: Path) -> None:
    h = make_wg_harness(tmp_path)
    h.sim.inject(WgfmuStatusFault(status="aborted"))
    with pytest.raises(WgfmuRunFailed, match="ended aborted") as caught, h.transaction() as tx:
        body(tx, h)
    assert caught.value.status == "aborted" and "measure_values" not in h.spy.names()
    assert tx.cleanup is not None and tx.cleanup.verified == "sim_state" and not tx.cleanup.latched_fault
    assert_wgfmu_invariant(h, tx)
