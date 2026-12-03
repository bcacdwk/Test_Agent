"""The MFCMU part of the global invariant v2 (blueprint v2 2.6): no MFCMU source command or frequency outside the
compiled envelope ever reached the transport (``assert_cmu_within_envelope``, over the commands in ``CMU_SOURCES``),
and the C-V matrices' envelope (``ENVELOPE``: the MFCMU in slot ``CMU``, AC part ``AC``)."""

from __future__ import annotations

from b1500_test_agent.models.plan import AcEnvelope, ChannelEnvelope, CompiledEnvelope
from b1500_test_agent.transport.sim.state import CommandRecord

CMU = 7

AC = AcEnvelope(max_vrms=0.05, max_dc_v=2.0, f_min_hz=1e4, f_max_hz=1e6)

ENVELOPE = CompiledEnvelope(channels={CMU: ChannelEnvelope(role="a", max_abs_v=2.0, max_abs_i=1e-3,
                                                           function="cmu_high", ac=AC)})

CMU_SOURCES = {"ACV", "DCV", "WDCV", "WACV", "PDCV", "PWDCV", "MDCV"}


def assert_cmu_within_envelope(log: list[CommandRecord], envelope: CompiledEnvelope = ENVELOPE) -> None:
    """No MFCMU source or frequency outside ``envelope`` reached the transport (dropped records included)."""
    for record in log:
        if record.mnemonic not in CMU_SOURCES | {"FC", "WFC"}:
            continue
        channel = int(record.args[0])
        env = envelope.channels.get(channel)
        assert env is not None and env.ac is not None, f"MFCMU command outside the allowlist: {record.command}"
        values = [float(a) for a in record.args[1:]]
        if record.mnemonic in ("WDCV", "WFC", "WACV"):
            values = values[1:3]  # start, stop
        elif record.mnemonic == "PWDCV":
            values = values[1:4]  # base, start, stop
        if record.mnemonic in ("FC", "WFC"):
            assert all(env.ac.f_min_hz <= v <= env.ac.f_max_hz for v in values), record.command
        elif record.mnemonic in ("ACV", "WACV"):
            assert all(0 <= v <= env.ac.max_vrms for v in values), record.command
        else:
            assert all(abs(v) <= env.ac.max_dc_v for v in values), record.command
