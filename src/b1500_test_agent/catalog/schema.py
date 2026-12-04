"""Recipe files and the values passed between planner, measurement kinds and executor.

``parse_recipe_file`` turns a YAML file under ``recipes/`` into a ``models.recipe.Recipe`` (``sha256`` = digest of the
raw bytes, never written in the file) plus its mapping as written (the input of the definition digest, which must not
depend on the schema). ``CompiledKindPlan`` is what ``MeasurementKind.compile`` returns, ``RawAcquisition`` what
``acquire`` returns. The recipe-input helpers below are the one home of the kinds' parameter parsing: ``$param``
references resolve only in ``setting_value`` (there is no other expression language).
"""

from __future__ import annotations

import copy
import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar

import yaml
from pydantic import BaseModel, JsonValue, ValidationError

from b1500_test_agent.config import load_yaml
from b1500_test_agent.driver.b1500 import RawBlock
from b1500_test_agent.errors import InvalidInputError
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.common import JsonScalar
from b1500_test_agent.models.plan import CompiledEnvelope, Estimate, PlanRecord
from b1500_test_agent.models.recipe import PARAM_REF, Recipe, RoleSpec
from b1500_test_agent.models.routing import Route
from b1500_test_agent.models.sources import SOURCE_PLAN_KEY
from b1500_test_agent.models.spgu import SPGU_PROGRAMS_KEY

RECIPE_SUFFIX = ".yaml"

M = TypeVar("M", bound=BaseModel)


class CompileError(InvalidInputError):
    """A measurement kind cannot compile the request (e.g. a role function the kind does not support)."""


class RecipeFileError(ValueError):
    """A recipe file does not parse or validate; ``problems`` lists every reason (one line each)."""

    def __init__(self, source: str, problems: list[str]) -> None:
        self.source = source
        self.problems = list(problems)
        super().__init__(f"{source}: " + "; ".join(self.problems))


@dataclass(frozen=True)
class CompiledKindPlan:
    """Result of ``MeasurementKind.compile``: envelope, estimate, FLEX preview, program (JSON, hashed) and the
    switch routes per phase (a kind that routes no switch leaves it empty; R-PIN-01 then blocks roles whose
    terminal is wired through a switch)."""

    envelope: CompiledEnvelope
    estimate: Estimate
    flex_preview: list[str] = field(default_factory=list)
    program: dict[str, JsonValue] = field(default_factory=dict)
    routes_by_phase: dict[str, list[Route]] = field(default_factory=dict)


@dataclass
class RawAcquisition:
    """Result of ``MeasurementKind.acquire``: raw measurement blocks in read order (each already saved to the run
    folder by the transaction before parsing) and kind-specific result facts; ``ok`` is false when the kind's own
    result says the operation failed (e.g. a self-test failure code)."""

    blocks: list[RawBlock] = field(default_factory=list)
    kind_result: dict[str, JsonScalar] = field(default_factory=dict)
    ok: bool = True
    message: str = ""


def recipe_sha256(raw: bytes) -> str:
    """Recipe digest: sha256 of the raw file bytes (any edit, comments included, gives a new digest)."""
    return hashlib.sha256(raw).hexdigest()


def parse_recipe(raw: bytes, *, source: str) -> Recipe:
    """One recipe file (UTF-8 YAML) as a ``Recipe``; raises ``RecipeFileError`` (``parse_recipe_file``)."""
    return parse_recipe_file(raw, source=source)[0]


def parse_recipe_file(raw: bytes, *, source: str) -> tuple[Recipe, dict[str, Any]]:
    """The ``Recipe`` and a copy of the file's parsed YAML mapping as written.

    Raises:
        RecipeFileError: On YAML errors, a non-mapping top level, a ``sha256`` key in the file, or schema errors
            (one problem per field, including ``$param`` references that do not resolve).
    """
    try:
        data = load_yaml(raw)
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise RecipeFileError(source, [f"not valid UTF-8 YAML: {exc}"]) from None
    if not isinstance(data, dict):
        raise RecipeFileError(source, ["the top level must be a mapping"])
    if "sha256" in data:
        raise RecipeFileError(source, ["sha256 is computed at load and must not be written in the file"])
    definition = copy.deepcopy(data)
    try:
        return Recipe.model_validate({**data, "sha256": recipe_sha256(raw)}), definition
    except ValidationError as exc:
        problems = []
        for err in exc.errors(include_url=False, include_input=False):
            where = ".".join(str(part) for part in err["loc"]) or "recipe"
            problems.append(f"{where}: {err['msg']}")
        raise RecipeFileError(source, problems) from None


# -- recipe inputs (every CompileError names the setting or parameter) --------------------------------------------


def setting_value(role: RoleSpec, key: str, params: Mapping[str, Quantity], default: Any = None) -> Any:
    """Role setting ``key`` with a ``$param`` reference resolved (``default`` when absent or without a value)."""
    raw = role.settings.get(key)
    if raw is None:
        return default
    if isinstance(raw, str):
        match = PARAM_REF.match(raw)
        if match:
            quantity = params.get(match.group(1))
            return default if quantity is None else quantity.value
    return raw


def param_value(params: Mapping[str, Quantity], name: str, default: Any = None) -> Any:
    """The value of the resolved parameter ``name`` (``default`` when the plan has none)."""
    quantity = params.get(name)
    return default if quantity is None else quantity.value


def finite_number(value: object, what: str) -> float:
    """``value`` as a finite number (booleans refused)."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise CompileError(f"{what} must be a finite number, got {value!r}")
    return float(value)


def integer(value: object, what: str, low: int | None = None, high: int | None = None) -> int:
    """``value`` as an integer within ``low``..``high`` (a float with an integer value counts; booleans refused)."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or (low is not None and value < low) \
            or (high is not None and value > high):
        if low is not None and high is not None:
            kind = f"an integer {low} to {high}"
        else:
            kind = "a positive integer" if low == 1 else "an integer"
        raise CompileError(f"{what} must be {kind}, got {value!r}")
    return value


def choice(value: object, choices: Sequence[str], what: str) -> str:
    """``value`` if it is one of ``choices``."""
    if not isinstance(value, str) or value not in choices:
        raise CompileError(f"{what} must be one of {list(choices)}, got {value!r}")
    return value


def flag(value: object, what: str) -> bool:
    """``value`` if it is a bool."""
    if not isinstance(value, bool):
        raise CompileError(f"{what} must be true or false, got {value!r}")
    return value


def on_grid(value: float, step: float) -> bool:
    """True when ``value`` is a whole multiple of ``step`` (relative tolerance 1e-6 of a step)."""
    return abs(value / step - round(value / step)) < 1e-6


def load_program(plan: PlanRecord, model: type[M], what: str) -> M:
    """``plan.program`` as ``model``, without the source plan and the SPGU programs stored beside it.

    Raises:
        CompileError: If the plan holds no valid ``what`` program.
    """
    data = {k: v for k, v in plan.program.items() if k not in (SOURCE_PLAN_KEY, SPGU_PROGRAMS_KEY)}
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise CompileError(f"plan {plan.plan_id} has no valid {what} program: {exc}") from None
