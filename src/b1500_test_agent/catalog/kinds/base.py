"""The ``MeasurementKind`` protocol: how a kind turns a recipe into instrument work.

``compile`` is pure (envelope, estimate, exact FLEX preview, JSON program); ``acquire`` runs the stored program
through the transaction's guarded driver, ``apply_plan_settings`` first; ``to_table`` builds the ``data.csv`` table
(``None`` for kinds without data). ``implemented_on`` names the backends with a code path (every shipped kind: all);
on any other backend R-REC-01 blocks the plan and the executor refuses it with zero I/O. A kind that compiles from
the content of ``file`` parameters sets ``reads_files = True`` and gets ``compile(..., files=ParamFiles)``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, get_args, runtime_checkable

import pandas as pd

from b1500_test_agent.catalog.schema import CompiledKindPlan, RawAcquisition
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import Backend
from b1500_test_agent.models.plan import ChannelBinding, PlanRecord
from b1500_test_agent.models.recipe import Recipe
from b1500_test_agent.models.station import StationProfile

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction


@runtime_checkable
class MeasurementKind(Protocol):
    """One measurement kind; the shipped kinds subclass it and keep the default ``implemented_on``."""

    kind_id: str
    implemented_on: frozenset[Backend] = frozenset(get_args(Backend))

    def compile(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                station: StationProfile) -> CompiledKindPlan:
        """Pure; raises ``CompileError`` for requests the kind cannot express (R-PIN-01 blocks unbound roles)."""
        ...

    def acquire(self, tx: Transaction, plan: PlanRecord) -> RawAcquisition:
        """Execute ``plan.program`` through ``tx.driver``; raises on any failure (the transaction cleans up)."""
        ...

    def to_table(self, raw: RawAcquisition, plan: PlanRecord) -> pd.DataFrame | None:
        """The ``data.csv`` table without the ``trust`` column, or ``None`` when the kind measures no data."""
        ...


def implemented_on(kind: MeasurementKind | None, backend: Backend) -> bool:
    """True when ``kind`` exists and has a code path for ``backend``."""
    return kind is not None and backend in kind.implemented_on
