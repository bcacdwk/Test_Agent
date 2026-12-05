"""Driver test helpers of ``tests/unit/``: a ``ReadTimeout`` stand-in and ``envelope``; the transport doubles
(``SpyTransport``, ``HwSpy``, ``Recorder`` and their answers) live in ``tests/support/spy_transport.py`` and are
re-exported here for the unit tests."""

from __future__ import annotations

from b1500_test_agent.models.plan import ChannelEnvelope, CompiledEnvelope
from tests.support.spy_transport import LOP_OFF, LRN0_ALL_OFF, NO_ERROR, UNT_NO_SPGU, HwSpy, Recorder, SpyTransport

__all__ = ["LOP_OFF", "LRN0_ALL_OFF", "NO_ERROR", "UNT_NO_SPGU", "HwSpy", "ReadTimeout", "Recorder", "SpyTransport",
           "envelope"]


class ReadTimeout(Exception):
    """Stand-in for ``TransportTimeout`` (the driver never catches transport errors)."""


def envelope(**channels: tuple[float, float]) -> CompiledEnvelope:
    """``envelope(ch1=(3.0, 1e-3))`` -> allowlist {1: max |V| 3 V, max |I| 1 mA}; keys are ``ch<number>``."""
    return CompiledEnvelope(
        channels={
            int(name.removeprefix("ch")): ChannelEnvelope(role=name, max_abs_v=v, max_abs_i=i)
            for name, (v, i) in channels.items()
        }
    )
