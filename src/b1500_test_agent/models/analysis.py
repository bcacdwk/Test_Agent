"""Value, trust, method and provenance models shared by plans, recipes and the analysis layer.

Resolved plan parameters are ``Quantity`` values; ``RunData.trusted`` takes a ``TrustPolicy``; an
``ExtractionResult`` (always derived) carries its ``MethodRecord`` and fit window.
"""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import Field, JsonValue, model_validator

from b1500_test_agent.models.common import StrictModel

Unit = Literal[
    "V", "A", "s", "Hz", "F", "S", "Ohm", "H", "rad", "deg", "1", "C",
    "A/m", "A/m^2", "F/m^2", "V/dec", "mV/dec", "mV/V", "cm^-2", "cm^-2 eV^-1", "m", "cm^-3", "MV/cm", "A/V^2",
    "1/V", "A^2/Hz", "V^2/Hz", "1/Hz", "uC/cm^2",
]  # fmt: skip
"""Closed unit vocabulary (``"1"``: dimensionless ratio); units are never inferred from magnitude."""

Bound = Literal["exact", "upper", "lower"]
"""``upper``/``lower``: the true value is at most/at least ``value`` (e.g. a current at the measurement floor)."""

ParamValue = bool | int | float | str | list[float]
"""Value types a resolved recipe parameter can take (``ParamSpec.type`` float, int, bool, enum, float_list)."""

StatusLetter = Literal["N", "T", "C", "V", "X", "F", "G", "S", "U", "D"]
"""Per-point measurement status letters of FMT 1/5/11/15 (Programming Guide Ed. 15 Table 1-10)."""

TrustLevel = Literal["ok", "limited", "untrusted"]
"""Per-point trust written to the ``trust`` column of ``data.csv``."""

ExtractionOutcome = Literal["ok", "refused", "failed"]
"""Outcome of one extraction: ``ok`` (value set), ``refused`` (untrusted data without ``force``) or ``failed`` (the
data does not allow the method, e.g. too few trusted points). Only ``ok`` carries a value."""

VthMethod = Literal["vth_linear_extrapolation", "vth_constant_current", "vth_max_gm"]
"""Threshold-voltage methods (names as in ``ANALYSIS_METHODS``)."""

Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
RunId = Annotated[str, Field(pattern=r"^[SH]\d{8}T\d{6}Z-[0-9a-f]{4}$")]
"""Archive run id: ``S`` (simulator) or ``H`` (hardware) + UTC ``YYYYMMDDThhmmssZ`` + ``-`` + 4 hex."""

PositiveFloat = Annotated[float, Field(gt=0)]


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


class Quantity(StrictModel):
    """A value with its unit (``None`` for counts, choices, flags); a unit or a non-exact ``bound`` needs a number."""

    value: ParamValue
    unit: Unit | None = None
    bound: Bound = "exact"

    @model_validator(mode="after")
    def _unit_and_bound_need_numbers(self) -> Quantity:
        numeric_list = isinstance(self.value, list)
        if self.unit is not None and not (_is_number(self.value) or numeric_list):
            raise ValueError(f"A {type(self.value).__name__} value cannot carry the unit {self.unit!r}.")
        if self.bound != "exact" and not _is_number(self.value):
            raise ValueError("Only a numeric scalar can be an upper or lower bound.")
        return self

    @property
    def is_number(self) -> bool:
        """True when ``value`` is a numeric scalar."""
        return _is_number(self.value)

    def as_float(self) -> float:
        """Return ``value`` as a float; raises ``TypeError`` unless it is a numeric scalar."""
        value = self.value
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise TypeError(f"Quantity value {value!r} is not a numeric scalar.")
        return float(value)


class QuantityRange(StrictModel):
    """A closed window ``[low, high]`` in one unit, e.g. the gate-voltage fit window of an extraction."""

    low: float
    high: float
    unit: Unit

    @model_validator(mode="after")
    def _ordered(self) -> QuantityRange:
        if not self.low < self.high:
            raise ValueError("low must be smaller than high.")
        return self

    def contains(self, value: float) -> bool:
        """True when ``low <= value <= high``."""
        return self.low <= value <= self.high


class TrustPolicy(StrictModel):
    """Which per-point status letters make a point ``limited`` or ``untrusted``.

    Field names match the recipe ``quality`` block. ``N`` is always ``ok``; every other Table 1-10 letter is in
    exactly one list, and ``V`` (data value 199.999E+99) is always ``untrusted``, as is anything that is not a
    Table 1-10 letter. Defaults: compliance (``C``, ``T``) is ``limited``, the rest ``untrusted``.
    """

    limited: list[StatusLetter] = Field(default_factory=lambda: ["C", "T"])
    untrusted: list[StatusLetter] = Field(default_factory=lambda: ["V", "X", "F", "D", "G", "S", "U"])

    @model_validator(mode="after")
    def _partition_of_status_letters(self) -> TrustPolicy:
        for name, letters in (("limited", self.limited), ("untrusted", self.untrusted)):
            if len(set(letters)) != len(letters):
                raise ValueError(f"{name} lists a status letter twice.")
            if "N" in letters:
                raise ValueError("N (normal) is always ok.")
        if set(self.limited) & set(self.untrusted):
            raise ValueError("A status letter cannot be both limited and untrusted.")
        missing = sorted(set(get_args(StatusLetter)) - {"N"} - set(self.limited) - set(self.untrusted))
        if missing:
            raise ValueError(f"Status letters {missing} must be classified as limited or untrusted.")
        if "V" in self.limited:
            raise ValueError("V marks invalid data (199.999E+99) and is always untrusted.")
        return self

    def classify(self, status: str) -> TrustLevel:
        """Trust level of one measurement-data status letter."""
        if status == "N":
            return "ok"
        if status in self.limited:
            return "limited"
        return "untrusted"


class DerivativeMethod(StrictModel):
    """Declared numerical derivative (e.g. for gm); no smoothing beyond the declared window."""

    name: Literal["central_difference", "savitzky_golay"]
    window_points: Annotated[int, Field(ge=3, le=101)] | None = None
    polyorder: Annotated[int, Field(ge=1, le=5)] | None = None

    @model_validator(mode="after")
    def _window_matches_method(self) -> DerivativeMethod:
        if self.name == "savitzky_golay":
            if self.window_points is None or self.polyorder is None:
                raise ValueError("savitzky_golay requires window_points and polyorder.")
            if self.window_points % 2 == 0 or self.polyorder >= self.window_points:
                raise ValueError("window_points must be odd and larger than polyorder.")
        elif self.window_points is not None or self.polyorder is not None:
            raise ValueError("central_difference takes no window_points or polyorder.")
        return self


class MethodRecord(StrictModel):
    """Which method produced a derived value; ``script`` is the ``work/`` path of an ad-hoc script, if any."""

    name: Identifier
    version: str = Field(min_length=1)
    params: dict[str, JsonValue] = Field(default_factory=dict)
    script: str | None = None


class Provenance(StrictModel):
    """Where a recipe's defaults and ranges come from (manual pages, ``lwp`` scripts, literature; never the deck)."""

    sources: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list)


class QualityReport(StrictModel):
    """Post-run data-quality classification (``assess_quality``, rule R-QUAL-*; ``quality.json``).

    ``counts`` maps each status letter seen (unknown codes verbatim) to its number of measured values, ``columns``
    the same per measured column; ``fractions`` is the share of rows per trust level (a row takes the worst level
    of its values); ``noise`` a robust noise estimate per column and ``snr`` its signal range over that noise (0
    when not estimable); ``verdict`` the worst row level, at least ``limited`` when ``noise_floor`` is not empty.
    """

    counts: dict[str, Annotated[int, Field(ge=0)]]
    fractions: dict[TrustLevel, Annotated[float, Field(ge=0, le=1)]]
    noise: dict[str, float] = Field(default_factory=dict)
    verdict: TrustLevel
    warnings: list[str] = Field(default_factory=list)
    points: Annotated[int, Field(ge=0)] = 0
    columns: dict[str, dict[str, Annotated[int, Field(ge=0)]]] = Field(default_factory=dict)
    snr: dict[str, Annotated[float, Field(ge=0)]] = Field(default_factory=dict)
    aborted: Annotated[int, Field(ge=0)] = 0
    """Rows of dummy data after an automatic abort on compliance (``WM 2``): no data, counted as limited."""
    noise_floor: list[str] = Field(default_factory=list)
    """Analysed response columns (``primary``) that are noise-dominated or whose noise is not estimable."""


class ExtractionResult(StrictModel):
    """One derived value from an analysis method; always ``derived``, never a measured value.

    ``window`` is the fit window, ``points_excluded`` counts excluded points by reason, ``fit`` holds named fit
    outputs. ``outcome`` is ``ok`` exactly when ``value`` is set; otherwise ``error`` says why, so a refusal is a
    result, never an exception. ``forced_on_untrusted`` flags a value from untrusted data (``options.force``);
    ``bound`` other than ``exact`` marks a limit (e.g. a current at the floor); ``classification`` is the verdict
    of a classifying method (``open``/``short``/``in_range``, ``pass``/``fail``).
    """

    method: Identifier
    quantity: Identifier
    value: float | None
    unit: Unit
    derived: Literal[True] = True
    method_record: MethodRecord
    window: QuantityRange | None
    points_used: Annotated[int, Field(ge=0)]
    points_excluded: dict[str, Annotated[int, Field(ge=0)]]
    fit: dict[str, float]
    warnings: list[str]
    forced_on_untrusted: bool = False
    outcome: ExtractionOutcome = "ok"
    error: str | None = None
    bound: Bound = "exact"
    classification: Identifier | None = None

    @model_validator(mode="after")
    def _value_iff_ok(self) -> ExtractionResult:
        if (self.value is not None) != (self.outcome == "ok"):
            raise ValueError("value is set exactly when outcome is 'ok'.")
        if (self.outcome != "ok") != bool(self.error):
            raise ValueError("error explains every outcome other than 'ok' and only those.")
        if self.bound != "exact" and self.value is None:
            raise ValueError("Only a value can be an upper or lower bound.")
        return self
