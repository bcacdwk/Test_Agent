"""A mnemonic without a simulator handler queues error 100 for ``ERRX?`` and is logged ``unsupported``."""

from __future__ import annotations

import pytest

from tests.support.scenarios import errx_all, run


@pytest.mark.parametrize(
    "command",
    ["ERR?", "EMG? 100", "TSR 1", "TI 1,0", "TC 7,0", "TV 1,0", "TTI 1,0", "TMACV 7,0",
     "*LRN? 33", "INTLKVTH 0", "IN", "RZ 1", "FOO", "*SRE 32"],
)  # fmt: skip
def test_unsupported_command_queues_error_100_and_is_logged(make_sim, command: str) -> None:
    sim = make_sim()
    sim.write(command)
    [record] = [r for r in sim.instrument.command_log if r.line == command]
    assert record.outcome == "unsupported" and record.error == 100
    assert sim.query("ERRX?") == '100,"Undefined GPIB command."'
    assert sim.query("ERRX?") == '0,"No Error."'


def test_unsupported_command_stops_the_rest_of_its_line(make_sim) -> None:
    sim = make_sim()
    sim.write("CN 1;FOO;CN 3")
    log = [r for r in sim.instrument.command_log if r.line == "CN 1;FOO;CN 3"]
    assert [(r.mnemonic, r.outcome) for r in log] == [("CN", "ok"), ("FOO", "unsupported"), ("CN", "rejected")]
    assert errx_all(sim) == [100]
    outputs = sim.instrument.outputs()
    assert outputs[1].output_on and not outputs[3].output_on


def test_lowercase_and_compact_syntax_are_accepted(make_sim) -> None:
    sim = make_sim()
    run(sim, "cn1,3", "DV1,0,0.5,1E-3", " dz ")
    assert sim.instrument.outputs()[1].output_on and sim.instrument.outputs()[1].voltage == 0.0


def test_input_buffer_overflow_is_error_150(make_sim) -> None:
    sim = make_sim()
    sim.write("CN " + ",".join(["1"] * 130))
    assert errx_all(sim) == [150]
    assert not sim.instrument.outputs()[1].output_on
