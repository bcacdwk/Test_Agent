"""Live WGFMU facts for snapshots, the pre-execute rules (R-WG-01) and the read-only probe.

``library_probe`` (the DLL probe: a file read, never a load; ``None`` for the simulated library), ``read_channels``
(``open_session`` -> ``channel_ids`` -> ``close_session``, the close always attempted), ``check_session`` (adds
``status``, whose failure is kept apart; never raises a ``WgfmuError``) and ``bound`` (audits the library calls of a
block). All of them only read: opening a library session and reading the channel ids and the status change no output,
TODO(verify)[L0.A2, L8.A1]. The library needs the B1500A without the FLEX link's exclusive VISA lock: callers release
it or close the FLEX link first; the simulator refuses online calls while the lock is held, as the lab's VISA would.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from b1500_test_agent.models.station import DllProbe
from b1500_test_agent.transport.audit import AuditSink
from b1500_test_agent.transport.base import unwrap
from b1500_test_agent.transport.wgfmu.api import WgfmuApi, WgfmuError
from b1500_test_agent.transport.wgfmu.audit import AuditingWgfmu
from b1500_test_agent.transport.wgfmu.dll import WgfmuDll


def library_probe(wgfmu: WgfmuApi | None) -> DllProbe | None:
    """The DLL probe of ``wgfmu`` when it is the ctypes binding (looking through wrappers), else ``None``."""
    inner = unwrap(wgfmu) if wgfmu is not None else None
    return inner.probe() if isinstance(inner, WgfmuDll) else None


@contextlib.contextmanager
def bound(wgfmu: WgfmuApi, sink: AuditSink | None, *, run: str | None = None, tx: str | None = None,
          intent: str | None = None) -> Iterator[None]:
    """Audit the library calls of the block into ``sink`` with ``run``/``tx``/``intent`` (an ``AuditingWgfmu``;
    other implementations are used as they are)."""
    if not isinstance(wgfmu, AuditingWgfmu):
        yield
        return
    previous = wgfmu.sink
    if sink is not None:
        wgfmu.sink = sink
    try:
        with wgfmu.bind(run=run, tx=tx, intent=intent):
            yield
    finally:
        wgfmu.sink = previous


def read_channels(wgfmu: WgfmuApi, resource: str, *, then: Callable[[list[int]], None] | None = None) -> list[int]:
    """``open_session(resource)`` -> ``channel_ids()`` (-> ``then(channels)``, more reads in the same session) ->
    ``close_session()``; the close is attempted after a failure too, and a close failure after a successful read
    raises."""
    wgfmu.open_session(resource)
    try:
        channels = wgfmu.channel_ids()
        if then is not None:
            then(channels)
    except BaseException:
        with contextlib.suppress(Exception):
            wgfmu.close_session()
        raise
    wgfmu.close_session()
    return channels


@dataclass(frozen=True)
class SessionCheck:
    """What the probe's library session found: the channel ids and ``(status, elapsed_s, total_s)`` (``None`` where
    not read), the failure of ``open_session`` or ``channel_ids`` (``error``), a failure of ``status``
    (``status_error``: the channels were read; the idle ``getStatus`` answer is unverified, TODO(verify)[L8.A10]) and
    a failure of the closing ``close_session``. ``ok``: open, channel ids and close succeeded."""

    channels: list[int] | None = None
    status: tuple[int, float, float] | None = None
    error: WgfmuError | None = None
    close_error: WgfmuError | None = None
    status_error: WgfmuError | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.close_error is None


def check_session(wgfmu: WgfmuApi, resource: str) -> SessionCheck:
    """``open_session`` -> ``channel_ids`` -> ``status`` (only after the channel ids) -> ``close_session`` (the
    close whenever the open succeeded); a ``status`` failure goes to ``status_error``; never raises a
    ``WgfmuError``."""
    try:
        wgfmu.open_session(resource)
    except WgfmuError as exc:
        return SessionCheck(error=exc)
    channels: list[int] | None = None
    status: tuple[int, float, float] | None = None
    error: WgfmuError | None = None
    status_error: WgfmuError | None = None
    try:
        channels = wgfmu.channel_ids()
    except WgfmuError as exc:
        error = exc
    if error is None:
        try:
            status = wgfmu.status()
        except WgfmuError as exc:
            status_error = exc
    close_error = None
    try:
        wgfmu.close_session()
    except WgfmuError as exc:
        close_error = exc
    return SessionCheck(channels=channels, status=status, error=error, close_error=close_error,
                        status_error=status_error)
