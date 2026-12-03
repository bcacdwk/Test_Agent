"""A virtual clock for code that waits with ``time.monotonic``/``time.sleep`` (e.g. ``fsio``'s Windows retry):
tests patch the module's ``time`` with it, so retry counts and budgets do not depend on the machine's speed."""

from __future__ import annotations


class FakeClock:
    """Stand-in for ``fsio.time``: ``sleep`` advances ``monotonic`` at once and is recorded."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
