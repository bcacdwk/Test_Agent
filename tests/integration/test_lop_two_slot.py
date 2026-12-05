"""The ``LOP?`` positive control on a two-slot SMU (S-4): an HPSMU named by its smaller slot answers ``00`` there and
its status in the higher slot (PG p447 (4-129)), so the control reads the higher slot; the simulator answers the same
way. Backend visa over the visa-loop bus (the simulator backend has no control)."""

from __future__ import annotations

from pathlib import Path

from b1500_test_agent.models.plan import ChannelEnvelope, CompiledEnvelope
from b1500_test_agent.models.station import InstalledModule, ModuleInventory, SimScenario
from b1500_test_agent.session.transaction import lop_slot
from b1500_test_agent.transport.sim import SimTransport
from tests.support.fake_visa import LoopBus
from tests.support.safety_harness import DRAIN, Harness
from tests.support.scenarios import load_scenario, noiseless
from tests.support.visa_world import visa_harness

BULK = 5
"""The nmos_basic bulk SMU, here an HPSMU (B1510A) in slots 5-6."""
ENVELOPE = CompiledEnvelope(channels={
    DRAIN: ChannelEnvelope(role="drain", max_abs_v=0.5, max_abs_i=1e-3),
    BULK: ChannelEnvelope(role="bulk", max_abs_v=0.5, max_abs_i=1e-3),
})


def hpsmu_scenario() -> SimScenario:
    """nmos_basic with the MPSMUs of slots 5 and 6 replaced by one HPSMU in slots 5-6 (bulk on SMU5)."""
    base = noiseless(load_scenario("nmos_basic"))
    data = base.model_dump(mode="json")
    data["slots"] = [s for s in data["slots"] if s["slot"] not in (5, 6)] + [{"slot": 5, "model": "B1510A"}]
    return SimScenario.model_validate(data)


def harness(tmp_path: Path) -> tuple[Harness, LoopBus]:
    bus = LoopBus(tmp_path / "bus", hpsmu_scenario())
    return visa_harness(tmp_path / "state", bus), bus


def test_the_simulator_reports_a_two_slot_smu_in_its_higher_slot() -> None:
    sim = SimTransport(hpsmu_scenario(), state_file=None)
    sim.open()
    try:
        sim.write("CN 3,5")
        assert sim.query("LOP?") == "LOP00,00,01,00,00,01,00,00,00,00"  # HRSMU 3 in slot 3, HPSMU 5 in slot 6
        sim.write("CL")
        assert sim.query("LOP?") == "LOP" + ",".join(["00"] * 10)
    finally:
        sim.close()


def test_an_hpsmu_passes_the_control_with_00_in_its_lower_slot(tmp_path: Path) -> None:
    h, bus = harness(tmp_path)
    with h.session.transaction(intent="lop two slot", envelope=ENVELOPE, run=None) as tx:
        tx.snapshot()  # the executor's pre-run snapshot: UNT? names the HPSMU in slot 5
        tx.driver.enable([DRAIN, BULK])
        control = tx.lop_positive_control([DRAIN, BULK])
    assert control is not None and control.ok
    assert control.codes == {3: "01", 6: "01"}  # slot 5 read 00, which no longer fails the control
    assert "slot 6 reports the HPSMU of channel 5 (its higher slot)" in control.detail
    assert tx.cleanup is not None and tx.cleanup.verified == "lop" and not tx.cleanup.latched_fault
    assert tx.cleanup.positive_control == control
    assert h.session.fault_latch.get() is None
    bus.instrument.assert_safe()


def test_without_an_earlier_inventory_the_control_reads_unt_first(tmp_path: Path) -> None:
    h, bus = harness(tmp_path)
    with h.session.transaction(intent="lop two slot", envelope=ENVELOPE, run=None) as tx:
        tx.driver.enable([BULK])
        start = len(bus.instrument.command_log)
        control = tx.lop_positive_control([BULK])
    assert control is not None and control.ok and control.codes == {6: "01"}
    sent = [r.mnemonic for r in bus.instrument.command_log[start:] if r.outcome == "ok"]
    assert sent[:2] == ["UNT?", "LOP?"]
    assert tx.cleanup is not None and tx.cleanup.verified == "lop"


def test_the_slot_map() -> None:
    inventory = ModuleInventory(modules=[InstalledModule(slot=3, model="B1517A", revision="0"),
                                         InstalledModule(slot=5, model="B1510A", revision="0"),
                                         InstalledModule(slot=7, model="B1512A", revision="0")])
    assert lop_slot(3, inventory) == (3, None)
    assert lop_slot(5, inventory) == (6, "HPSMU")
    assert lop_slot(501, inventory) == (6, "HPSMU")
    assert lop_slot(7, inventory) == (8, "HCSMU")  # assumed like the HPSMU (TODO(verify)[L1.A4] in the code)
    assert lop_slot(5, None) == (5, None)  # unknown inventory: the own slot, which fails closed on a two-slot SMU
