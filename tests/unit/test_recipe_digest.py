"""The recipe definition digest follows the recipe file, never the code's recipe schema
(``models.validation.recipe_definition_sha256``; ``validation/hw/README.md``).

A hardware validation record pins its recipe's definition digest (``recipe_sha256``), and ``b1500 dev recipe-check``
keeps a recipe ``hw_validated`` only while the current file still has that digest. The digest is the sha256 of the
canonical JSON of the file's parsed YAML mapping (``RecipeEntry.definition``) without the top-level keys
``DEFINITION_EXCLUDED`` (``status``, ``provenance``, ``card``). Hence:

- a field added with a default to ``Recipe``, ``RoleSpec``, ``ParamSpec``, ``QualityCriteria`` or ``AnalysisSpec``
  leaves the digest of every committed recipe unchanged, and every reviewed record pinned before such a change still
  satisfies recipe-check after it (a digest of the model's dump moved with every schema change);
- an edit of any other value (a role, a parameter, quality, an analysis, ``version`` ...) changes it;
- status, provenance and card edits, comments, formatting, quoting and key order do not;
- the encoding is pinned by a known answer: changing it would orphan every record just as a schema change would.

Reviewed records are built in temporary folders only, never in ``validation/hw/`` (no fabricated hardware evidence).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel, Field, create_model

from b1500_test_agent.catalog import schema
from b1500_test_agent.catalog.registry import RecipeRegistry
from b1500_test_agent.catalog.schema import parse_recipe_file
from b1500_test_agent.config import load_yaml
from b1500_test_agent.devtools.recipe_check import check_recipes
from b1500_test_agent.models.analysis import Identifier
from b1500_test_agent.models.recipe import AnalysisSpec, ParamSpec, QualityCriteria, Recipe, RoleSpec
from b1500_test_agent.models.validation import DEFINITION_EXCLUDED, recipe_definition_sha256

ROOT = Path(__file__).resolve().parents[2]
RECIPES = ROOT / "recipes"
CARDS = (".agents", "skills", "b1500-test", "cards")
IDVG = RECIPES / "mosfet" / "idvg.yaml"
NOTE = "notes_for_humans"
"""The field the extended schema adds (with a default) to the recipe and to every nested model a recipe file fills."""
RUN = "H20261201T093012Z-1a2b"
RUN_2 = "H20261202T101500Z-3c4d"


def _extend(model: type[BaseModel], **fields: Any) -> Any:
    """``model`` with the defaulted field ``NOTE`` added (and ``fields`` overridden): same name, same validators."""
    return create_model(model.__name__, __base__=model, **{NOTE: (str, "")}, **fields)


def extended_schema() -> type[Recipe]:
    """``Recipe`` with one defaulted field more on the recipe and on each nested model of a recipe file (roles,
    parameters, quality, analyses): what a future schema change looks like to every unchanged recipe file."""
    role, param, quality, analysis = (_extend(m) for m in (RoleSpec, ParamSpec, QualityCriteria, AnalysisSpec))
    extended: type[Recipe] = _extend(
        Recipe, roles=(dict[Identifier, role], ...), params=(dict[Identifier, param], ...), quality=(quality, ...),
        analysis_defaults=(list[analysis], Field(default_factory=list)))
    return extended


def _digests(registry: RecipeRegistry) -> dict[str, str]:
    return {recipe_id: registry.entry(recipe_id).definition_sha256 for recipe_id in registry.ids()}


def _file_digest(text: str) -> str:
    return recipe_definition_sha256(parse_recipe_file(text.encode("utf-8"), source="test")[1])


# -- a schema change does not move the digest --------------------------------------------------------------------------


def test_a_defaulted_schema_field_leaves_every_committed_digest_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    before = RecipeRegistry.load(RECIPES, repo_root=ROOT)
    digests = _digests(before)
    assert before.problems() == [] and len(digests) > 1
    extended = extended_schema()
    monkeypatch.setattr(schema, "Recipe", extended)
    after = RecipeRegistry.load(RECIPES, repo_root=ROOT)
    assert after.problems() == [] and after.ids() == before.ids()
    for recipe_id in after.ids():
        recipe = after.get(recipe_id)
        # The extended schema is the one in use, and it changes the model and its dump for every recipe.
        assert isinstance(recipe, extended) and getattr(recipe, NOTE) == ""
        assert all(getattr(role, NOTE) == "" for role in recipe.roles.values())
        assert all(getattr(param, NOTE) == "" for param in recipe.params.values())
        assert getattr(recipe.quality, NOTE) == ""
        assert all(getattr(spec, NOTE) == "" for spec in recipe.analysis_defaults)
        assert recipe.model_dump(mode="json") != before.get(recipe_id).model_dump(mode="json")
        assert after.entry(recipe_id).definition == before.entry(recipe_id).definition
    assert _digests(after) == digests


def _promoted_tree(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """A temporary repository with the committed recipes and cards, a reviewed record per recipe pinning its digest
    (drafted before the promotion), then every recipe promoted: ``status: hw_validated`` (whatever the committed file
    says) and, where none is listed yet, the record's run in ``provenance.validation_runs``. Returns the root and the
    pinned digests."""
    root = tmp_path / "repo"
    shutil.copytree(RECIPES, root / "recipes")
    shutil.copytree(ROOT.joinpath(*CARDS), root.joinpath(*CARDS))
    registry = RecipeRegistry.load(root / "recipes", repo_root=root)
    pinned = _digests(registry)
    folder = root / "validation" / "hw"
    folder.mkdir(parents=True)
    for recipe_id in registry.ids():
        entry = registry.entry(recipe_id)
        record = {"stage": "L4", "recipe_id": recipe_id, "recipe_version": entry.recipe.version,
                  "recipe_sha256": pinned[recipe_id], "backend": "visa", "runs": [RUN], "result": "pass",
                  "operator": "test", "date": "2026-12-01", "reviewer": "test reviewer", "reviewed_on": "2026-12-02"}
        (folder / f"{recipe_id}.yaml").write_text(yaml.safe_dump(record, sort_keys=False), encoding="utf-8")
        text = entry.path.read_text(encoding="utf-8")
        promoted = re.sub(r"(?m)^status: \w+$", "status: hw_validated", text).replace(
            "validation_runs: []", f"validation_runs: [{RUN}]")
        assert promoted.count("\nstatus: hw_validated\n") == 1 and "validation_runs: []" not in promoted, recipe_id
        entry.path.write_text(promoted, encoding="utf-8")
    return root, pinned


def _check(root: Path):
    return check_recipes(root / "recipes", repo_root=root, validation_dir=root / "validation" / "hw")


def test_reviewed_records_survive_a_schema_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The case that matters after the first hardware session: every recipe promoted on a reviewed record, then a
    defaulted field added to the schema: recipe-check stays clean, no record is stale."""
    root, pinned = _promoted_tree(tmp_path)
    report = _check(root)
    assert report.ok, report.problems[:3]
    assert {r.id for r in report.recipes if r.status == "hw_validated" and r.record} == set(pinned)
    monkeypatch.setattr(schema, "Recipe", extended_schema())
    report = _check(root)
    assert report.ok, report.problems[:3]
    assert {r.id for r in report.recipes if r.status == "hw_validated" and r.record} == set(pinned)
    assert report.notes == [] and all(r.problems == [] for r in report.records)
    assert _digests(RecipeRegistry.load(root / "recipes", repo_root=root)) == pinned


# -- what the digest covers --------------------------------------------------------------------------------------------


def _leaves(value: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], Any, Any]]:
    """Every (path, container, key) of a nested mapping/list, containers included."""
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, item in items:
        yield (*path, key), value, key
        yield from _leaves(item, (*path, key))


SENTINEL = "edited"


def test_every_value_outside_the_excluded_keys_counts_and_nothing_inside_them_does() -> None:
    """Every committed recipe: changing any value at any depth outside ``DEFINITION_EXCLUDED`` changes the digest;
    changing or dropping an excluded key does not. The registry keeps the mapping exactly as the file parses."""
    registry = RecipeRegistry.load(RECIPES, repo_root=ROOT)
    checked = 0
    for recipe_id in registry.ids():
        entry = registry.entry(recipe_id)
        definition = entry.definition
        assert definition == load_yaml(entry.path.read_bytes())
        base = recipe_definition_sha256(definition)
        assert base == entry.definition_sha256
        for path, container, key in list(_leaves(definition)):
            if path[0] in DEFINITION_EXCLUDED:
                continue
            original = container[key]
            container[key] = SENTINEL if original != SENTINEL else "other"
            try:
                assert recipe_definition_sha256(definition) != base, (recipe_id, path)
            finally:
                container[key] = original
            checked += 1
        for key in DEFINITION_EXCLUDED & set(definition):
            assert recipe_definition_sha256({**definition, key: SENTINEL}) == base, (recipe_id, key)
            assert recipe_definition_sha256({k: v for k, v in definition.items() if k != key}) == base
        assert recipe_definition_sha256(definition) == base
    assert checked > 1000


@pytest.mark.parametrize("old, new", [
    ("version: 1\n", "version: 2\n"),
    ("title: MOSFET transfer curve", "title: MOSFET Id-Vg"),
    ("kind: smu_staircase", "kind: smu_sampling"),
    ("device_types: [nmos, pmos, igzo_tft]", "device_types: [nmos]"),
    ("    measure: [I]\n    module_types: [MPSMU, HRSMU, HPSMU]\n    settings: {start",
     "    measure: [I, V]\n    module_types: [MPSMU, HRSMU, HPSMU]\n    settings: {start"),
    ("    prefer: HRSMU\n", "    prefer: MPSMU\n"),
    ("settings: {v: $vd, icomp: $icomp_drain}", "settings: {v: 0.05, icomp: $icomp_drain}"),
    ("  source: {function: ground, allow_gndu: true}", "  source: {function: ground, allow_gndu: false}"),
    ("default: 0.05", "default: 0.1"),
    ("range: [-5, 5]", "range: [-4, 5]"),
    ("vg_points: {type: int, default: 101", "vg_points: {type: int, default: 201"),
    ("doc: Gate sweep start.", "doc: Gate sweep start (V)."),
    ("quality: {limited: [C, T], untrusted: [V,", "quality: {limited: [C], untrusted: [T, V,"),
    ("max_limited_fraction_in_fit: 0.05}", "max_limited_fraction_in_fit: 0.1}"),
    ("subtract_half_vd: true", "subtract_half_vd: false"),
    ("{method: vth_linear_extrapolation, options: {window: max_gm, subtract_half_vd: true}}",
     "{method: vth_linear_extrapolation, options: {subtract_half_vd: true}}"),
    ("analysis_defaults:\n", "always_confirm: [destructive]\nanalysis_defaults:\n"),
])  # fmt: skip
def test_a_measurement_edit_changes_the_digest(old: str, new: str) -> None:
    """Edits of a committed recipe file that still parse as a recipe: each changes the digest."""
    text = IDVG.read_text(encoding="utf-8")
    assert text.count(old) == 1
    assert _file_digest(text.replace(old, new)) != _file_digest(text)


@pytest.mark.parametrize("status", ["draft", "sim_validated", "hw_validated"])
def test_the_promotion_edits_do_not_change_it(status: str) -> None:
    """A promotion edits ``status`` and ``provenance.validation_runs``; whatever the committed file says today, neither
    edit moves the digest its reviewed record pins."""
    text = IDVG.read_text(encoding="utf-8")
    edited, statuses = re.subn(r"(?m)^status: \w+$", f"status: {status}", text)
    edited, runs = re.subn(r"validation_runs: \[[^\]\n]*\]", f"validation_runs: [{RUN}, {RUN_2}]", edited)
    assert (statuses, runs) == (1, 1) and edited != text
    assert _file_digest(edited) == _file_digest(text)


@pytest.mark.parametrize("old, new", [
    ("    - Programming Guide Ed. 15", "    - a reviewer's note\n    - Programming Guide Ed. 15"),
    ("card: .agents/skills/b1500-test/cards/smu/mosfet-idvg.md", "card: null"),
    ("id: mosfet.idvg\n", "# promoted after the L4 review\nid: mosfet.idvg\n"),
    ("title: MOSFET transfer curve (Id-Vg, linear region) for Vth/gm/SS/Ion-Ioff",
     "title: \"MOSFET transfer curve (Id-Vg, linear region) for Vth/gm/SS/Ion-Ioff\""),
    ("id: mosfet.idvg\nversion: 1\n", "version: 1\nid: mosfet.idvg\n"),
    ("quality: {limited: [C, T], untrusted: [V, X, F, D, G, S, U], max_limited_fraction_in_fit: 0.05}",
     "quality:\n  max_limited_fraction_in_fit: 0.05\n  untrusted: [V, X, F, D, G, S, U]\n  limited:\n    - C\n    - T"),
    # another spelling of true: YAML 1.2 core reads True, not yes (text since WP30.30, config_yaml)
    ("  source: {function: ground, allow_gndu: true}", "  source:   {allow_gndu: True,   function: 'ground'}"),
])  # fmt: skip
def test_promotion_provenance_card_and_formatting_do_not_change_it(old: str, new: str) -> None:
    text = IDVG.read_text(encoding="utf-8")
    assert text.count(old) == 1
    assert _file_digest(text.replace(old, new)) == _file_digest(text)


# -- the encoding ------------------------------------------------------------------------------------------------------


def test_the_encoding_is_pinned() -> None:
    """Canonical JSON: keys sorted at every depth, no whitespace, non-ASCII kept as UTF-8, numbers as Python writes
    them (``1e-06``; ``10`` and ``10.0`` are different content), the excluded keys dropped at the top level only."""
    definition = {
        "version": 1, "id": "demo.recipe", "title": "Ω gate – 1 µA",
        "params": {"vg": {"range": [-10, 10.0], "default": 1.0e-6, "doc": "x"}, "on": {"default": True}},
        "roles": {"gate": {"settings": {"start": "$vg", "status": "kept"}, "card": None}},
        "status": "hw_validated", "card": "cards/x.md", "provenance": {"sources": ["a"]}, "sha256": "0" * 64,
    }
    text = ('{"id":"demo.recipe","params":{"on":{"default":true},"vg":{"default":1e-06,"doc":"x","range":[-10,10.0]}},'
            '"roles":{"gate":{"card":null,"settings":{"start":"$vg","status":"kept"}}},"title":"Ω gate – 1 µA",'
            '"version":1}')
    digest = recipe_definition_sha256(definition)
    assert digest == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert digest == "0c54cb8cba8e7bbdf0ac28289044b5d8c5e14980b92699ae8155facce23f9443"
    reordered = dict(reversed(list(definition.items())))
    assert recipe_definition_sha256(reordered) == digest
    assert recipe_definition_sha256({**definition, "version": 1.0}) != digest


def test_only_a_plain_mapping_is_hashed() -> None:
    """A ``Recipe`` is refused (its dump follows the schema); so are values JSON cannot express."""
    entry = RecipeRegistry.load(RECIPES, repo_root=ROOT).entry("mosfet.idvg")
    with pytest.raises(TypeError, match=r"parsed mapping \(RecipeEntry.definition\), not Recipe"):
        recipe_definition_sha256(entry.recipe)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        recipe_definition_sha256({"params": {"x": {"default": float("inf")}}})
    with pytest.raises(TypeError):
        recipe_definition_sha256({"title": dt.date(2026, 12, 1)})
    assert recipe_definition_sha256({"provenance": {"reviewed": dt.date(2026, 12, 1)}}) == \
        hashlib.sha256(b"{}").hexdigest()


def test_the_registry_mapping_shares_no_object_with_the_model() -> None:
    """The kept mapping is the file's, independent of the validated model (a list default is not the same list)."""
    entry = RecipeRegistry.load(RECIPES, repo_root=ROOT).entry("spgu.alwg_sequence")
    levels = entry.definition["params"]["levels"]["default"]
    assert levels == entry.recipe.params["levels"].default and levels is not entry.recipe.params["levels"].default
