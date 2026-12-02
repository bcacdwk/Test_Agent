"""Tool responses stay within 2k tokens (blueprint 5.1), counted with tiktoken ``o200k_base`` on the JSON a client
receives; ``get_run`` downsamples data rows and ``list_runs`` trims entries to fit. Also checks that the service's
``approx_tokens`` never undercounts (it is the run-time guard, used without a tokenizer download)."""

from __future__ import annotations

import json
import warnings

import pytest

from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.devtools import budget
from b1500_test_agent.models.plan import RuleFinding
from b1500_test_agent.models.results import PlanValidation
from b1500_test_agent.service import RESPONSE_TOKEN_BUDGET, approx_tokens
from b1500_test_agent.service.common import TRIM_TARGET
from b1500_test_agent.service.core import fit_plan_validation
from tests.adapters.helpers import call_tool, call_tools, mcp_server
from tests.integration.helpers import IDVG, REPO_ROOT, World


@pytest.fixture(scope="module")
def count() -> budget.TokenCounter:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        counter = budget.load_counter()
    if not counter.method.startswith("tiktoken"):
        pytest.skip("o200k_base is not available offline; the chars/3.5 fallback cannot check JSON numbers")
    return counter


def check(counter: budget.TokenCounter, payload: dict) -> int:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    tokens = counter.count(text)
    assert tokens <= RESPONSE_TOKEN_BUDGET, (tokens, text[:300])
    assert approx_tokens(text) >= tokens
    return tokens


def test_every_tool_response_fits(world: World, count: budget.TokenCounter) -> None:
    server = mcp_server(world)
    plan = call_tool(server, "validate_plan", **IDVG, params={"vg_points": 1001})
    assert plan["tier"] == "ok"
    run = call_tool(server, "run_plan", plan_id=plan["plan_id"])
    assert run["ok"], run["message"]
    run_id = run["run_id"]
    payloads = call_tools(server, [
        ("station_status", {}),
        ("list_recipes", {}),
        ("list_recipes", {"recipe_id": "mosfet.idvg"}),
        ("list_recipes", {"family": "smu"}),
        ("validate_plan", {**IDVG, "params": {"vg_stop": 60.0, "icomp_drain": 1.0}}),
        ("list_runs", {}),
        ("get_run", {"run_id": run_id}),
        ("get_run", {"run_id": run_id, "include": ["summary", "quality", "data", "audit", "notes"],
                     "max_points": 10000}),
        ("get_run", {"run_id": run_id, "include": ["data"], "max_points": 10000}),
        ("analyze_run", {"run_id": run_id, "method": "vth_linear_extrapolation"}),
        ("analyze_run", {"run_id": run_id, "method": "quality_report"}),
        ("annotate_run", {"run_id": run_id, "text": "x" * 2000}),
        ("safe_shutdown", {"reason": "budget"}),
    ])
    for payload in [plan, run, *payloads]:
        check(count, payload)
    data_only = payloads[8]["data"]
    assert data_only["rows_total"] == 1001 and 20 <= data_only["rows_returned"] < 1001
    everything = payloads[7]
    assert everything["data"]["rows_returned"] >= 10 and everything["audit"]


def test_list_runs_is_trimmed_to_the_budget(world: World, count: budget.TokenCounter) -> None:
    server = mcp_server(world)
    plan = call_tool(server, "validate_plan", **IDVG)
    run = call_tool(server, "run_plan", plan_id=plan["plan_id"])
    index = world.runs_dir / "index.jsonl"
    line = index.read_text(encoding="utf-8").splitlines()[0]
    entry = json.loads(line)
    with index.open("a", encoding="utf-8", newline="\n") as handle:
        for n in range(300):
            entry.update({"run_id": f"S20261117T{n:06d}Z-{n % 9999:04x}", "label": "batch " + "y" * 60,
                          "started_at": f"2026-11-17T{n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}+00:00"})
            handle.write(json.dumps(entry) + "\n")
    payload = call_tool(server, "list_runs", limit=200)
    check(count, payload)
    assert payload["total"] == 301 and 5 <= len(payload["runs"]) < 200
    assert payload["runs"][0]["run_id"] == run["run_id"]  # newest first


def test_station_status_names_every_profile_as_the_config_grows(world: World, count: budget.TokenCounter) -> None:
    """``config.files`` drops example pin-map and DUT-profile files first, then the others (``fit_config_files``,
    WP7.3); every profile stays named and settings, station and policy stay listed."""
    world.write_config("policy.yaml", {"soft_limits": {"voltage_v": 2.0}})
    server = mcp_server(world)
    payload = call_tool(server, "station_status")
    check(count, payload)
    keys = {f["key"]: f["source"] for f in payload["config"]["files"]}
    assert payload["config"]["files_omitted"] > 0 and not any(
        k.startswith(("pinmaps/", "duts/")) and src == "example" for k, src in keys.items())
    assert {"settings", "station"} <= set(keys) and keys["policy"] == "override"
    profile = {"device_type": "resistor", "description": "budget check",
               "terminals": {"a": {"max_abs_v": 1.0, "max_abs_i": 1e-3}, "b": {"max_abs_v": 1.0, "max_abs_i": 1e-3}}}
    for n in range(40):
        world.write_config(f"duts/resistor-budget-{n:02d}.yaml", profile)
    payload = call_tool(mcp_server(world), "station_status")
    check(count, payload)
    assert len(payload["dut_profiles"]) >= 40 and not any(
        f["key"].startswith(("pinmaps/", "duts/")) for f in payload["config"]["files"])
    assert payload["config"]["files_omitted"] >= 40 + len(payload["pin_maps"])


NOTES = ["测量完成，探针重新落针后漏电流正常。" * 20, "Vth = 0.4306 V; dVth < 5 mV, uA range, SIMULATED HRSMU " * 20,
         "S20261117T152235Z-5a8a,-1.000e+00,1.234e-12,N\n" * 30]


@pytest.mark.parametrize("text", NOTES)
def test_notes_of_any_script_stay_within_the_budget(world: World, count: budget.TokenCounter, text: str) -> None:
    server = mcp_server(world)
    plan = call_tool(server, "validate_plan", **IDVG)
    run = call_tool(server, "run_plan", plan_id=plan["plan_id"])
    for _ in range(4):
        assert call_tool(server, "annotate_run", run_id=run["run_id"], text=text[:2000])["ok"]
    payload = call_tool(server, "get_run", run_id=run["run_id"], include=["summary", "data", "notes"])
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    assert count.count(encoded) <= RESPONSE_TOKEN_BUDGET
    assert approx_tokens(text) >= 0.95 * count.count(text)  # within the 5 % trim headroom even for odd text



@pytest.fixture(scope="module")
def recipe_ids() -> list[str]:
    return sorted(RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT).ids())


def test_the_detail_of_every_recipe_fits(world: World, count: budget.TokenCounter, recipe_ids: list[str]) -> None:
    """``list_recipes(recipe_id)`` of every recipe fits; a trimmed detail says what it omitted and keeps every
    parameter with its type, unit, default, range and choices (``fit_recipe_detail``)."""
    registry = RecipeRegistry.load(REPO_ROOT / "recipes", repo_root=REPO_ROOT)
    payloads = call_tools(mcp_server(world), [("list_recipes", {"recipe_id": r}) for r in recipe_ids])
    trimmed = []
    for recipe_id, payload in zip(recipe_ids, payloads, strict=True):
        check(count, payload)
        params = payload["recipe"]["params"]
        assert {name: (spec["type"], spec["unit"], spec["default"], spec["range"], spec["choices"])
                for name, spec in params.items()} == {
            name: (spec.type, spec.unit, spec.default, list(spec.range) if spec.range else None, spec.choices)
            for name, spec in registry.get(recipe_id).params.items()}, recipe_id
        if "omitted to fit the response budget" in payload["message"]:
            trimmed.append(recipe_id)
            assert payload["message"].startswith(f"{recipe_id}@") and all(not s["doc"] for s in params.values())
    assert trimmed and "mosfet.idvg" not in trimmed  # the long FeFET schedules trim, the S1 recipe does not
    whole = payloads[recipe_ids.index("mosfet.idvg")]["recipe"]
    assert whole["params"]["vg_stop"]["doc"] and whole["roles"]["gate"]["settings"]


def test_validate_plan_fits_for_every_recipe_and_for_long_requests(world: World, count: budget.TokenCounter,
                                                                    recipe_ids: list[str]) -> None:
    """``validate_plan`` of every recipe on a pin map that does not fit most of them (many findings), with 25 and 60
    unknown parameters and with a 300-value list fits; the trimmed result keeps the tier, the confirmation reasons
    and the summary, counts the findings it does not show and shows long lists as spans (``fit_plan_validation``)."""
    server = mcp_server(world)
    payloads = call_tools(server, [("validate_plan", {"recipe_id": r, "pin_map": "mosfet-4t"}) for r in recipe_ids])
    for payload in payloads:
        check(count, payload)
    assert [p["tier"] for p in payloads].count("blocked") > len(recipe_ids) // 2  # most bind badly: many findings
    for unknown in (25, 60):
        payload = call_tool(server, "validate_plan", **IDVG, params={f"bogus_{n:02d}": 1.0 for n in range(unknown)})
        check(count, payload)
        shown = len(payload["findings"])
        assert payload["tier"] == "blocked" and 1 <= shown < unknown
        assert f"showing {shown} of {unknown} findings ({unknown - shown} block not shown" in payload["message"]
    values = [round(0.01 * k, 2) for k in range(1, 301)]
    payload = call_tool(server, "validate_plan", recipe_id="mosfet.idvg_family", pin_map="mosfet-4t",
                        dut_profile="nmos-generic", params={"vd_values": values})
    tokens = check(count, payload)
    assert payload["resolved"]["params"]["vd_values"] == "0.01..3.0 V (300 values)" and tokens < 1000
    assert "long parameter lists shown as spans" in payload["message"]
    short = call_tool(server, "validate_plan", recipe_id="mosfet.idvg_family", pin_map="mosfet-4t",
                      dut_profile="nmos-generic", params={"vd_values": [0.1, 0.5, 1.0]})
    assert short["resolved"]["params"]["vd_values"] == "[0.1, 0.5, 1.0] V"  # a result within the budget is whole


def test_a_trimmed_plan_keeps_its_blocks_and_confirmations_first() -> None:
    """Findings are cut by severity (block, confirm, warn, info), in their order within a severity; the tier, the
    confirmation reasons and the summary stay as they are."""
    def finding(n: int, severity: str) -> RuleFinding:
        return RuleFinding(rule_id="R-PARAM-01", severity=severity, message=f"finding {n} " + "x" * 300,  # type: ignore[arg-type]
                           source="recipe", reason="dut_envelope" if severity == "confirm" else None)

    severities = ["info"] * 20 + ["confirm", "warn", "block", "info", "confirm"] + ["warn"] * 10
    findings = [finding(n, s) for n, s in enumerate(severities)]
    result = PlanValidation(ok=True, status="needs_confirmation", backend="sim", simulated=True,
                            message="plan P needs a human confirmation (dut_envelope)", tier="needs_confirmation",
                            summary="mosfet.idvg@1 | summary", findings=findings,
                            confirm_reasons=["dut_envelope"])
    trimmed = fit_plan_validation(result, {})
    kept = [int(f.message.split()[1]) for f in trimmed.findings]
    assert 3 <= len(kept) < len(findings) and kept == sorted(kept)  # in their original order
    assert {20, 22, 24} <= set(kept)  # the block and both confirmations
    assert (trimmed.tier, trimmed.summary, trimmed.confirm_reasons) == (result.tier, result.summary,
                                                                        result.confirm_reasons)
    assert trimmed.message.startswith(result.message) and f"showing {len(kept)} of 35 findings (" in trimmed.message
    assert approx_tokens(trimmed.model_dump_json()) <= TRIM_TARGET
