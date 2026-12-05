"""The ``irange`` recipe enum (``auto`` and the SMU range tokens, PG p337 (4-19) Table 4-3): ``measure_range_a`` maps
a token to its full scale and treats ``auto`` exactly as an absent ``irange``; R-ASU-01 judges the mapped range as it
judges a number, so no token gets past it."""

from __future__ import annotations

from typing import Any

import pytest

from b1500_test_agent.driver.modules import I_RANGE_FULL_SCALE
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.plan import RuleFinding
from b1500_test_agent.models.recipe import RoleSpec
from b1500_test_agent.rules.builtin import measure_range_a
from b1500_test_agent.rules.builtin.common import AUTO_RANGE, CURRENT_RANGE_TOKENS
from tests.support.plans import IDVG, context, engine, recipe

ENUM_REC = recipe(IDVG, roles={**IDVG["roles"], "drain": {**IDVG["roles"]["drain"], "settings": {
    "v": "$vd", "icomp": "$icomp_drain", "irange": "$irange"}}}, params={**IDVG["params"], "irange": {
        "type": "enum", "choices": [AUTO_RANGE, *CURRENT_RANGE_TOKENS], "default": AUTO_RANGE}})
"""``mosfet.idvg`` whose drain takes ``irange`` as the enum of the SMU recipes."""


def role(**settings: Any) -> RoleSpec:
    return RoleSpec(function="bias_v", measure=["I"], settings={"v": 0.1, "icomp": 1e-3, **settings})


def blocks(params: dict[str, Any]) -> list[RuleFinding]:
    cfg, ctx = context(rec=ENUM_REC, params=params)
    return [f for f in engine(cfg).evaluate(ctx, "plan").findings
            if f.rule_id == "R-ASU-01" and f.severity == "block"]


def test_the_tokens_are_the_table_4_3_ranges_of_codes_8_to_20() -> None:
    assert list(CURRENT_RANGE_TOKENS.values()) == [I_RANGE_FULL_SCALE[c] for c in range(8, 21)]


@pytest.mark.parametrize(("token", "amps"), sorted(CURRENT_RANGE_TOKENS.items()))
def test_a_token_maps_to_its_full_scale(token: str, amps: float) -> None:
    assert measure_range_a(role(irange="$irange"), {"irange": Quantity(value=token)}) == amps
    assert measure_range_a(role(irange=token), {}) == amps


@pytest.mark.parametrize("asu", [None, False, True])
def test_auto_is_the_same_as_no_irange(asu: bool | None) -> None:
    extra = {} if asu is None else {"asu_1pa": "$asu"}  # a literal bool setting would read as a float
    params = {} if asu is None else {"asu": Quantity(value=asu)}
    expected = measure_range_a(role(**extra), params)
    assert measure_range_a(role(irange="$irange", **extra), {**params, "irange": Quantity(value="auto")}) == expected
    assert expected == (1e-12 if asu else None)


def test_unknown_text_stays_text_and_r_asu_01_blocks_it() -> None:
    assert measure_range_a(role(irange="5na"), {}) == "5na"
    found = blocks({"irange": "auto"})
    assert found == []
    cfg, ctx = context(rec=recipe(IDVG, roles={**IDVG["roles"], "drain": {**IDVG["roles"]["drain"], "settings": {
        "v": "$vd", "icomp": "$icomp_drain", "irange": "5na"}}}))
    [finding] = [f for f in engine(cfg).evaluate(ctx, "plan").findings
                 if f.rule_id == "R-ASU-01" and f.severity == "block"]
    assert "is not a positive full scale" in finding.message and finding.observed == "5na"


def test_r_asu_01_judges_a_token_as_its_number() -> None:
    """The drain of ``mosfet-4t`` is SMU3 (an HRSMU) behind ASU3 of unknown presence on the example station."""
    for token in ("10pa", "1na", "100ma"):
        assert blocks({"irange": token}) == [], token
    [asu] = blocks({"irange": "1pa"})
    assert "needs ASU" in asu.message and "unknown presence" in asu.message
    [missing] = blocks({"irange": "1a"})
    assert "has no 1 A range" in missing.message
