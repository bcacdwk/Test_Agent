"""Import layering of ``src/b1500_test_agent`` (blueprint 2; v3 plan §3.1):

    adapters -> {deploy, bringup, devtools} -> service -> {catalog, rules, archive, analysis, manuals} -> session
    -> driver -> transport; models is a leaf; fsio (file primitives) imports only models and errors.

Ranks (a module may import its own component, the package root and components of lower or equal rank):

==== ==========================================================================================================
rank components
==== ==========================================================================================================
0    ``models`` (leaf: imports only ``models``)
1    ``errors``, ``paths``, ``config`` (shared foundations: import only ``models`` and each other), ``fsio`` (atomic
     writes, locked appends, file digests, host name: imports only ``models`` and ``errors``), ``config_yaml`` (the
     YAML 1.2 core scalars of ``config.load_yaml``: imports no package module) and ``config_lint`` (the plausibility
     warnings of ``config check``: imports only ``models``)
2    ``transport``
3    ``driver``
4    ``session``
5    ``catalog``, ``rules``, ``archive``, ``analysis``, ``manuals`` (peers)
6    ``service``
7    ``adapters``, ``devtools`` (peers; ``adapters/cli/`` runs the dev tools), ``deploy`` (the operator path:
     ``update``, ``doctor``, ``harness init`` and the checks they call) and ``bringup`` (lab helpers; blueprint v2
     2.1, v2.1 plan §4.1)
==== ==========================================================================================================

Extra rules: ``analysis`` never imports ``session``, ``driver``, ``transport`` or ``catalog`` (blueprint 2 and
``analysis/AGENTS.md``); ``deploy`` never imports ``devtools`` or ``adapters`` (the operator path does not depend on
maintainer tooling; ``devtools`` may import ``deploy``); ``fsio`` imports only ``models`` and ``errors``; ``manuals``
imports only ``models``, ``paths`` and ``fsio``, ``bringup`` only ``service``, ``models`` and ``fsio`` (blueprint v2
2.1); only ``adapters/mcp_server.py`` imports ``fastmcp`` (``devtools/`` and ``deploy/`` are exempt: the token
counter loads FastMCP apps, WP0.3).
Every import statement counts, including function-level and ``TYPE_CHECKING`` imports. A new top-level module must be
added to ``RANKS`` before it can be imported.

Per-family packages (blueprint 2.2, 9; WP5.2), checked inside their component:

- ``driver/flex/`` holds pure builders: it imports only ``models`` and ``driver.flex`` itself;
- ``driver.ops`` (the operations mixins) is imported only by the facade ``driver/b1500.py`` and by ``driver/ops/``;
  everything else uses ``B1500Driver``;
- ``transport.sim.units`` (the simulator units) is imported only by the dispatcher ``transport/sim/instrument.py``
  and by ``transport/sim/units/``;
- ``bringup/`` is a chain ``station -> records -> steps -> verify -> ledger``: each module imports only the ones after
  it (``ledger`` imports only ``models`` and ``fsio``; ``__init__`` imports nothing). Every module of ``bringup/``
  has a row in ``CHAIN``.

The dependency line of ``docs/architecture.md``, ``README.md`` and ``AGENTS.md`` (``adapters -> {deploy, bringup,
devtools} -> service -> ...``), the leaves AGENTS.md names, and the architecture page's "imports
only" rules follow these tables (last section).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from tests.support import sources

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "b1500_test_agent"
PACKAGE_DIR = ROOT / "src" / PACKAGE

RANKS: dict[str, int] = {
    "models": 0,
    "errors": 1,
    "paths": 1,
    "config": 1,
    "fsio": 1,
    "config_yaml": 1,
    "config_lint": 1,
    "transport": 2,
    "driver": 3,
    "session": 4,
    "catalog": 5,
    "rules": 5,
    "archive": 5,
    "analysis": 5,
    "manuals": 5,
    "service": 6,
    "adapters": 7,
    "devtools": 7,
    "deploy": 7,
    "bringup": 7,
}
FORBIDDEN: dict[str, frozenset[str]] = {"analysis": frozenset({"session", "driver", "transport", "catalog"}),
                                        "deploy": frozenset({"devtools", "adapters"})}
ONLY: dict[str, frozenset[str]] = {"fsio": frozenset({"models", "errors"}),
                                   "config_yaml": frozenset(),
                                   "config_lint": frozenset({"models"}),
                                   "manuals": frozenset({"models", "paths", "fsio"}),
                                   "bringup": frozenset({"service", "models", "fsio"})}
"""Component -> the only other components it may import (``fsio`` only models/errors; blueprint v2 2.1:
``manuals`` imports only models/paths, ``bringup`` only service/models; each of these may use the file primitives of
``fsio``)."""
CHAIN: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "bringup/__init__.py": (frozenset(), frozenset()),
    "bringup/station.py": (frozenset({"service", "models", "fsio"}), frozenset({"records", "steps", "ledger"})),
    "bringup/records.py": (frozenset({"service", "models", "fsio"}), frozenset({"steps", "ledger"})),
    "bringup/steps.py": (frozenset({"service", "models", "fsio"}), frozenset({"verify", "ledger"})),
    "bringup/verify.py": (frozenset({"service", "models", "fsio"}), frozenset({"ledger"})),
    "bringup/ledger.py": (frozenset({"models", "fsio"}), frozenset()),
}
"""``bringup/`` file -> (the other components it may import, the modules of ``bringup`` it may import): the chain
station -> records -> steps -> verify -> ledger of v2.1 plan §4.1 (the verbs, verifiers and ledger never import the
status and record helpers)."""
FASTMCP_ALLOWED_FILES = frozenset({"adapters/mcp_server.py"})
FASTMCP_ALLOWED_COMPONENTS = frozenset({"devtools", "deploy"})
_FASTMCP = re.compile(r"^fastmcp(\.|$)")

PURE_PACKAGES: dict[str, tuple[str, ...]] = {
    "driver/flex/": (f"{PACKAGE}.models", f"{PACKAGE}.driver.flex"),
}
"""Package path -> the only package-internal modules its files may import (pure builders)."""

PRIVATE_PACKAGES: dict[str, frozenset[str]] = {
    f"{PACKAGE}.driver.ops": frozenset({"driver/b1500.py", "driver/ops/"}),
    f"{PACKAGE}.transport.sim.units": frozenset({"transport/sim/instrument.py", "transport/sim/units/"}),
}
"""Module prefix -> the files (or folders, trailing ``/``) that may import it (facade or dispatcher only)."""


def _module_parts(rel: str) -> list[str]:
    """``driver/b1500.py`` -> ``[PACKAGE, "driver", "b1500"]``; ``__init__.py`` names its package."""
    parts = [PACKAGE, *rel.removesuffix(".py").split("/")]
    return parts[:-1] if parts[-1] == "__init__" else parts


def imported_modules(source: str, rel: str) -> list[tuple[int, str]]:
    """``(line, absolute module name)`` of every import in a package file at ``rel`` (POSIX, package-relative).

    ``from X import name`` yields ``X.name`` so that ``from b1500_test_agent import config`` resolves to the
    ``config`` component; relative imports are resolved against the file's package.
    """
    is_package = rel.endswith("__init__.py")
    module_parts = _module_parts(rel)
    package_parts = module_parts if is_package else module_parts[:-1]
    found: list[tuple[int, str]] = []
    for node in ast.walk(sources.parsed(source)):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package_parts[: len(package_parts) - (node.level - 1)]
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            found.extend((node.lineno, f"{module}.{alias.name}" if module else alias.name) for alias in node.names)
    return found


def component_of(module: str) -> str | None:
    """Package component of an absolute module name: ``b1500_test_agent.driver.x`` -> ``driver``; ``""`` for the
    package root (or a root attribute such as ``__version__``); ``None`` outside the package."""
    parts = module.split(".")
    if parts[0] != PACKAGE:
        return None
    if len(parts) == 1 or (parts[1] not in RANKS and parts[1].startswith("__")):
        return ""
    return parts[1]


def layering_problems(source: str, rel: str) -> list[str]:
    """Problems of one package file (``rel`` relative to the package directory)."""
    parts = _module_parts(rel)
    own = parts[1] if len(parts) > 1 else ""
    problems: list[str] = []
    if own and own not in RANKS:
        return [f"{rel}: component {own!r} has no rank in RANKS"]
    if own in {key.split("/")[0] for key in CHAIN} and rel not in CHAIN:
        return [f"{rel}: module of {own}/ without a row in CHAIN"]
    pure = next((allowed for prefix, allowed in PURE_PACKAGES.items() if rel.startswith(prefix)), None)
    for line, module in imported_modules(source, rel):
        where = f"{rel}:{line}"
        if pure is not None and module.startswith(f"{PACKAGE}.") and not module.startswith(pure):
            problems.append(f"{where}: imports {module} (pure builder package; only {', '.join(pure)})")
        for private, owners in PRIVATE_PACKAGES.items():
            if (module == private or module.startswith(f"{private}.")) and not any(
                    rel == owner or (owner.endswith("/") and rel.startswith(owner)) for owner in owners):
                problems.append(f"{where}: imports {module} (only {', '.join(sorted(owners))} may)")
        if _FASTMCP.match(module) and rel not in FASTMCP_ALLOWED_FILES and own not in FASTMCP_ALLOWED_COMPONENTS:
            problems.append(f"{where}: imports {module} (only adapters/mcp_server.py may import fastmcp)")
        target = component_of(module)
        if rel in CHAIN and target is not None and target != "":
            components, modules = CHAIN[rel]
            parts = module.split(".")
            if target == own and (len(parts) < 3 or parts[2] not in modules):
                problems.append(f"{where}: imports {module} (in {own}/ the file imports only "
                                f"{', '.join(sorted(modules)) or 'no module of the package'})")
            elif target != own and target not in components:
                problems.append(f"{where}: {rel} imports only {', '.join(sorted(components)) or 'nothing'}, "
                                f"not {target}")
        if target is None or target == "" or target == own:
            continue
        if target not in RANKS:
            problems.append(f"{where}: imports unknown component {target!r}")
        elif own == "":
            problems.append(f"{where}: the package root must not import {target}")
        elif own == "models":
            problems.append(f"{where}: models is a leaf and must not import {target}")
        elif target in FORBIDDEN.get(own, frozenset()):
            problems.append(f"{where}: {own} must never import {target}")
        elif own in ONLY and target not in ONLY[own]:
            problems.append(f"{where}: {own} imports only {', '.join(sorted(ONLY[own]))}, not {target}")
        elif RANKS[target] > RANKS[own]:
            problems.append(f"{where}: {own} (rank {RANKS[own]}) must not import {target} (rank {RANKS[target]})")
    return problems


def test_package_follows_the_layering() -> None:
    files = sorted(PACKAGE_DIR.rglob("*.py"))
    assert len(files) > 20
    problems = []
    for path in files:
        rel = path.relative_to(PACKAGE_DIR).as_posix()
        problems.extend(layering_problems(sources.source(path), rel))
    assert problems == []


def test_the_family_package_rules_see_real_files() -> None:
    """The sub-package rules are not vacuous: the packages exist and their owners import them."""
    assert {p.name for p in (PACKAGE_DIR / "driver" / "flex").glob("*.py")} >= {"__init__.py", "core.py", "smu.py"}
    facade = (PACKAGE_DIR / "driver" / "b1500.py").read_text(encoding="utf-8")
    dispatcher = (PACKAGE_DIR / "transport" / "sim" / "instrument.py").read_text(encoding="utf-8")
    assert any(m.startswith(f"{PACKAGE}.driver.ops.") for _, m in imported_modules(facade, "driver/b1500.py"))
    assert any(m.startswith(f"{PACKAGE}.transport.sim.units.")
               for _, m in imported_modules(dispatcher, "transport/sim/instrument.py"))


def test_every_top_level_component_has_a_rank() -> None:
    components = {p.stem if p.is_file() else p.name for p in PACKAGE_DIR.iterdir() if p.suffix == ".py" or p.is_dir()}
    components -= {"__init__", "__pycache__"}
    assert components <= set(RANKS), sorted(components - set(RANKS))


def test_every_bringup_module_has_a_chain_row() -> None:
    """A new module in ``bringup/`` gets its place in the chain before it can be imported (no file escapes it)."""
    files = {p.relative_to(PACKAGE_DIR).as_posix() for p in (PACKAGE_DIR / "bringup").glob("*.py")}
    assert files == set(CHAIN)
    assert all(modules <= {f.removeprefix("bringup/").removesuffix(".py") for f in CHAIN}
               for _components, modules in CHAIN.values())


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("driver/b1500.py", "from b1500_test_agent.session.session import Session"),
        ("driver/b1500.py", "from ..session import Session"),
        ("transport/base.py", "from b1500_test_agent.driver import commands"),
        ("analysis/mosfet.py", "from b1500_test_agent.driver.parser import parse_fmt1"),
        ("analysis/mosfet.py", "import b1500_test_agent.transport.base"),
        ("analysis/dataset.py", "from b1500_test_agent import catalog"),
        ("models/plan.py", "from b1500_test_agent.config import ConfigLoader"),
        ("config.py", "from b1500_test_agent.driver.modules import module_spec"),
        ("session/transaction.py", "from b1500_test_agent.catalog.executor import Executor"),
        ("rules/builtin/core.py", "from b1500_test_agent.service import B1500Service"),
        ("service.py", "from b1500_test_agent.adapters import cli"),
        ("service.py", "import fastmcp"),
        ("adapters/cli/core.py", "from fastmcp import FastMCP"),
        ("driver/b1500.py", "def f():\n    from b1500_test_agent.catalog import kinds\n"),
        ("newlayer/x.py", "import os"),
        ("driver/flex/smu.py", "from b1500_test_agent.driver.guard import OutputGuard"),
        ("driver/flex/core.py", "from b1500_test_agent.driver.ops.core import CoreOps"),
        ("driver/flex/core.py", "from b1500_test_agent.transport.base import Transport"),
        ("catalog/kinds/smu_staircase.py", "from b1500_test_agent.driver.ops.smu import StaircaseSetup"),
        ("session/transaction.py", "from b1500_test_agent.driver.ops import core"),
        ("transport/factory.py", "from b1500_test_agent.transport.sim.units.smu import SmuUnit"),
        ("transport/sim/state.py", "from b1500_test_agent.transport.sim.units import base"),
        ("manuals/search.py", "from b1500_test_agent.config import ConfigLoader"),
        ("manuals/build.py", "from b1500_test_agent.errors import InvalidConfigError"),
        ("manuals/catalog.py", "from b1500_test_agent.service import B1500Service"),
        ("catalog/planner.py", "from b1500_test_agent.adapters.cli import manual"),
        ("fsio.py", "from b1500_test_agent.paths import Paths"),
        ("fsio.py", "from b1500_test_agent.config import load_yaml"),
        ("fsio.py", "from b1500_test_agent.session.lock import InstrumentLock"),
        ("models/run.py", "from b1500_test_agent.fsio import host_name"),
        ("bringup/ledger.py", "from b1500_test_agent.paths import Paths"),
        ("bringup/ledger.py", "from b1500_test_agent.service import B1500Service"),
        ("bringup/ledger.py", "from b1500_test_agent.bringup.verify import VERIFIERS"),
        ("bringup/verify.py", "from b1500_test_agent.bringup import steps"),
        ("bringup/steps.py", "from b1500_test_agent.bringup.records import record"),
        ("bringup/steps.py", "from b1500_test_agent.bringup.station import bringup_status"),
        ("bringup/records.py", "from b1500_test_agent.bringup.station import PROVENANCE"),
        ("bringup/records.py", "from .verify import VERIFIERS"),
        ("bringup/station.py", "from b1500_test_agent.deploy import doctor"),
        ("bringup/station.py", "from b1500_test_agent import bringup"),
        ("bringup/__init__.py", "from b1500_test_agent.bringup import steps"),
        ("bringup/__init__.py", "from b1500_test_agent.models.common import Backend"),
        ("bringup/newfile.py", "from b1500_test_agent.service import B1500Service"),
        ("service/probe.py", "from b1500_test_agent.bringup.ledger import load_stage"),
        ("deploy/update.py", "from b1500_test_agent.devtools.acceptance import harnesses"),
        ("deploy/doctor.py", "def f():\n    from b1500_test_agent.devtools import coverage\n"),
        ("deploy/budget.py", "from b1500_test_agent.adapters.mcp_server import create_server"),
        ("service/core.py", "from b1500_test_agent.deploy import doctor"),
        ("catalog/registry.py", "from b1500_test_agent.devtools import recipe_check"),
    ],
)
def test_checker_flags_violations(rel: str, source: str) -> None:
    assert layering_problems(source, rel)


TYPE_CHECKING_IMPORT = """
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from b1500_test_agent.transport.base import Transport
"""


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("driver/b1500.py", TYPE_CHECKING_IMPORT),
        ("driver/b1500.py", "from . import commands\nfrom .guard import OutputGuard\nfrom ..models.plan import X"),
        ("driver/guard.py", "from b1500_test_agent.errors import B1500Error"),
        ("session/transaction.py", "from b1500_test_agent.driver.b1500 import B1500Driver"),
        ("catalog/executor.py", "from b1500_test_agent.rules import engine\nfrom b1500_test_agent import archive"),
        ("analysis/dataset.py", "from b1500_test_agent.archive.store import RunStore\nimport pandas"),
        ("analysis/dataset.py", "from b1500_test_agent.config import ConfigLoader"),
        ("service.py", "from b1500_test_agent.session.session import Session"),
        ("adapters/mcp_server.py", "from fastmcp import FastMCP\nfrom b1500_test_agent.service import B1500Service"),
        ("adapters/cli/dev.py", "from b1500_test_agent.devtools import budget"),
        ("devtools/budget.py", "def f():\n    from fastmcp import Client\n"),
        ("models/plan.py", "from b1500_test_agent.models.common import StrictModel"),
        ("models/plan.py", "from b1500_test_agent import __version__"),
        ("paths.py", "from b1500_test_agent.errors import InvalidConfigError"),
        ("__init__.py", "import os"),
        ("driver/flex/smu.py", "from b1500_test_agent.driver.flex.core import _num\nimport math"),
        ("driver/flex/core.py", "from b1500_test_agent.models.measurement import CHANNEL_NUMBERS"),
        ("driver/b1500.py", "from b1500_test_agent.driver.ops.core import CoreOps"),
        ("driver/ops/smu.py", "from b1500_test_agent.driver.ops.core import DriverBase\nfrom ..flex import dv"),
        ("catalog/kinds/smu_staircase.py", "from b1500_test_agent.driver.b1500 import StaircaseSetup"),
        ("transport/sim/instrument.py", "from b1500_test_agent.transport.sim.units.core import CoreUnit"),
        ("transport/sim/units/smu.py", "from b1500_test_agent.transport.sim.units.base import handles"),
        ("manuals/search.py", "from b1500_test_agent.models.manuals import ManualHit\nfrom . import catalog"),
        ("manuals/catalog.py", "from b1500_test_agent.paths import find_repo_root\nimport pypdfium2"),
        ("devtools/coverage.py", "from b1500_test_agent.manuals import search"),
        ("service.py", "from b1500_test_agent.manuals.catalog import ManualPaths"),
        ("fsio.py", "import filelock\nfrom b1500_test_agent.errors import B1500Error"),
        ("fsio.py", "from b1500_test_agent.models.run import LockHolder"),
        ("session/lock.py", "from b1500_test_agent.fsio import atomic_write_json, remove_file"),
        ("archive/store.py", "from b1500_test_agent.fsio import append_line, sha256_file"),
        ("manuals/catalog.py", "from b1500_test_agent.fsio import sha256_file"),
        ("bringup/verify.py", "from b1500_test_agent.fsio import sha256_file"),
        ("bringup/ledger.py", "import filelock\nfrom b1500_test_agent.models.validation import LedgerEntry"),
        ("bringup/verify.py", "from b1500_test_agent.bringup.ledger import load_stage"),
        ("bringup/steps.py", "from b1500_test_agent.bringup.verify import Ctx\nfrom .ledger import State"),
        ("bringup/records.py", "from b1500_test_agent.bringup import steps as bringup_steps"),
        ("bringup/station.py", "from b1500_test_agent.bringup.records import _bringup_dir"),
        ("bringup/station.py", "from b1500_test_agent.service import B1500Service"),
        ("adapters/cli/bringup.py", "from b1500_test_agent.bringup import station"),
        ("adapters/cli/bringup.py", "from b1500_test_agent.deploy import doctor"),
        ("devtools/harness_qualify.py", "from b1500_test_agent.deploy import update"),
        ("devtools/acceptance/runner.py", "from b1500_test_agent.bringup.ledger import read_ledger"),
        ("devtools/acceptance/runner.py", "from b1500_test_agent.deploy import trust"),
        ("deploy/update.py", "from b1500_test_agent.deploy import doctor"),
        ("deploy/update.py", "from b1500_test_agent.session.lock import InstrumentLock"),
        ("deploy/budget.py", "def f():\n    from fastmcp import Client\n"),
        ("deploy/doctor.py", "from b1500_test_agent.manuals import search\nfrom b1500_test_agent.service import X"),
        ("config.py", "from b1500_test_agent.fsio import atomic_write_json"),
    ],
)
def test_checker_accepts_allowed_imports(rel: str, source: str) -> None:
    assert layering_problems(source, rel) == []


# -- the dependency lines of the docs --------------------------------------------------------------------------------


def _doc(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_the_dependency_lines_are_the_layering_test() -> None:
    """The dependency line of the architecture page, the README and AGENTS.md follows the import test's ranks, and
    the architecture page names its "imports only" rules."""
    line = ("adapters → {deploy, bringup, devtools} → service → {catalog, rules, archive, analysis, manuals} → "
            "session → driver → transport")
    for rel in ("docs/architecture.md", "README.md", "AGENTS.md"):
        assert line in " ".join(_doc(rel).replace("`", " ").split()), rel
    steps = [set(re.findall(r"[a-z]+", step)) for step in line.split("→")]
    # the operator path, the bring-up helpers and the dev tools rank with the adapters that run them
    assert steps[0] == {"adapters"} and steps[1] == {c for c, r in RANKS.items() if r == RANKS["adapters"]} - steps[0]
    ranks = [{RANKS[name] for name in step} for step in steps[1:]]
    assert all(len(r) == 1 for r in ranks) and [r.pop() for r in ranks] == [7, 6, 5, 4, 3, 2]
    # the leaves AGENTS.md names: models (rank 0) and the rank-1 foundations it lists
    assert RANKS["models"] == 0 and {RANKS[c] for c in ("errors", "paths", "fsio")} == {1}
    agents = " ".join(_doc("AGENTS.md").split())
    assert "`models`, `errors`, `paths` and `fsio` are leaves" in agents
    architecture = " ".join(_doc("docs/architecture.md").split())
    assert set(ONLY) == {"fsio", "manuals", "bringup", "config_yaml", "config_lint"}
    assert ONLY["fsio"] == {"models", "errors"} and "fsio: file primitives" in architecture
    assert "imports only models and errors" in architecture
    assert ONLY["config_yaml"] == set() and "config_yaml: the YAML 1.2 core scalars" in architecture
    assert "imports no package module" in architecture
    assert ONLY["config_lint"] == {"models"}
    assert "config_lint: the plausibility warnings of config check; imports only models" in architecture
    assert ("manuals: imports only models, paths and fsio; bringup: imports only service, models and fsio"
            in architecture)
    # the bring-up package: one chain of modules, each importing only the ones after it
    chain = "station → records → steps → verify → ledger"
    assert chain in architecture and "(ledger: only models and fsio)" in architecture
    modules = [name.strip() for name in chain.split("→")]
    for i, name in enumerate(modules):
        components, allowed = CHAIN[f"bringup/{name}.py"]
        assert allowed <= set(modules[i + 1:]), name
        assert components == ({"models", "fsio"} if name == "ledger" else ONLY["bringup"]), name
    assert ONLY["manuals"] == {"models", "paths", "fsio"} and ONLY["bringup"] == {"service", "models", "fsio"}
    # the operator path: a peer of devtools that never imports devtools or adapters
    assert RANKS["deploy"] == RANKS["devtools"] == RANKS["bringup"] and FORBIDDEN["deploy"] == {"devtools", "adapters"}
    assert "deploy never imports devtools or adapters, devtools may import deploy" in architecture
