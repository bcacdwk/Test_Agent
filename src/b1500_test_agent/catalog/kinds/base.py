"""The ``MeasurementKind`` protocol (blueprint 2.6) and helpers shared by the kinds.

A kind turns a recipe into instrument work in three steps:

- ``compile(recipe, params, binding, station)`` is pure (no I/O): the per-channel envelope the ``OutputGuard`` will
  enforce, the estimate, the exact FLEX preview (built with ``driver/flex/``) and a JSON program;
- ``acquire(tx, plan)`` executes the stored program through the transaction's guarded driver, after the plan's
  ``settings`` (the settings that outlive a transaction, at their initial values; ``smu_staircase.apply_plan_settings``,
  whose writes the planner puts at the head of the FLEX preview);
- ``to_table(raw, plan)`` turns the raw blocks into the tidy ``data.csv`` table (``None`` for kinds that measure
  no data, such as self-test).

``implemented_on`` lists the backends the kind has a code path for (every shipped kind: sim and visa); on any other
backend the registry reports its recipes as not runnable (``RecipeRegistry.runnable``), rule R-REC-01 blocks their
plans and the executor refuses them with zero I/O.

A kind that builds its program from the content of ``file`` parameters sets ``reads_files = True``; the planner then
calls ``compile(..., files=ParamFiles)`` (``catalog/files.py``: the verified bytes of the plan's files; WP10.4).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

import pandas as pd

from b1500_test_agent.catalog.schema import CompiledKindPlan, RawAcquisition
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import Backend
from b1500_test_agent.models.plan import ChannelBinding, PlanRecord
from b1500_test_agent.models.recipe import Recipe
from b1500_test_agent.models.station import StationProfile

if TYPE_CHECKING:
    from b1500_test_agent.session.transaction import Transaction

ALL_BACKENDS: frozenset[Backend] = frozenset({"sim", "visa"})


@runtime_checkable
class MeasurementKind(Protocol):
    """One measurement kind (``smu_staircase``, ``system`` ...)."""

    kind_id: str
    implemented_on: frozenset[Backend]

    def compile(self, recipe: Recipe, params: dict[str, Quantity], binding: ChannelBinding,
                station: StationProfile) -> CompiledKindPlan:
        """Pure: envelope, estimate, FLEX preview and program. Raises ``CompileError`` for requests the kind
        cannot express; missing bindings are skipped (the plan-phase rules block them)."""
        ...

    def acquire(self, tx: Transaction, plan: PlanRecord) -> RawAcquisition:
        """``apply_plan_settings(tx, plan)`` first, then execute ``plan.program`` through ``tx.driver`` (guarded);
        raises on any failure (the transaction cleans up)."""
        ...

    def to_table(self, raw: RawAcquisition, plan: PlanRecord) -> pd.DataFrame | None:
        """The tidy table of the ``data.csv`` contract (``analysis/dataset.py``) without the ``trust`` column, or
        ``None`` when the kind measures no data."""
        ...


def implemented_on(kind: MeasurementKind | None, backend: Backend) -> bool:
    """True when ``kind`` exists and has a code path for ``backend``."""
    return kind is not None and backend in kind.implemented_on
