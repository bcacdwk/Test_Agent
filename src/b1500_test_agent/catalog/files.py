"""``file`` recipe parameters: CSV files the planner reads once and hashes into the plan.

A value is ``recipes/waveforms/<name>.csv`` (the committed library) or ``work/waveforms/<name>.csv`` (ad hoc, always
confirmed: ``adhoc_recipe``, R-ALWAYS-01). At validation the path must stay inside its folder after resolving links
and hold at most ``FILE_PARAM_MAX_BYTES``; its sha256 goes into ``PlanRecord.files`` (and the plan hash), and the
bytes read then are the ones a kind compiles (``ParamFiles``). The run executes the hashed program and never reads
the file again.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from b1500_test_agent.catalog.schema import CompileError
from b1500_test_agent.models.analysis import Quantity
from b1500_test_agent.models.plan import ParamFile
from b1500_test_agent.models.recipe import FILE_PARAM_DIRS, FILE_PARAM_MAX_BYTES, Recipe, file_param_origin

LIBRARY_PREFIX = "recipes/waveforms/"
WORK_PREFIX = "work/waveforms/"
WAVEFORMS = "waveforms"


@dataclass(frozen=True)
class FileRoots:
    """Where the two ``file`` parameter folders live: ``<recipes dir>/waveforms`` and ``<work_dir>/waveforms``."""

    library: Path
    work: Path

    @classmethod
    def of(cls, recipes_dir: Path, work_dir: Path) -> FileRoots:
        return cls(library=Path(recipes_dir) / WAVEFORMS, work=Path(work_dir) / WAVEFORMS)

    def locate(self, value: str) -> Path:
        """The file a well-formed parameter value names (not yet checked for existence or containment)."""
        origin = file_param_origin(value)
        if origin is None:
            raise ValueError(f"{value!r} is not a {' or '.join(f'{p}<name>.csv' for p in FILE_PARAM_DIRS)} path")
        base, prefix = (self.library, LIBRARY_PREFIX) if origin == "library" else (self.work, WORK_PREFIX)
        return base.joinpath(*value[len(prefix):].split("/"))


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(value: str, roots: FileRoots) -> tuple[ParamFile, bytes | None]:
    """The ``ParamFile`` of one parameter value (sha256 and size, or the ``problem`` that makes it unusable) and the
    bytes it hashed."""
    origin = file_param_origin(value)
    if origin is None:
        raise ValueError(f"{value!r} is not a file parameter path")
    base = roots.library if origin == "library" else roots.work
    path = roots.locate(value)
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return ParamFile(path=value, origin=origin, problem=f"{value} does not exist"), None
    try:
        inside = resolved.is_relative_to(base.resolve())
    except OSError:
        inside = False
    if not inside:
        return ParamFile(path=value, origin=origin, problem=f"{value} resolves outside {base.name}/ (link)"), None
    if not resolved.is_file():
        return ParamFile(path=value, origin=origin, problem=f"{value} is not a file"), None
    try:
        size = resolved.stat().st_size
        if size > FILE_PARAM_MAX_BYTES:
            return ParamFile(path=value, origin=origin,
                             problem=f"{value} has {size} bytes, more than {FILE_PARAM_MAX_BYTES}"), None
        data = resolved.read_bytes()
    except OSError as exc:
        return ParamFile(path=value, origin=origin, problem=f"{value} cannot be read: {exc.strerror or exc}"), None
    if len(data) > FILE_PARAM_MAX_BYTES:  # grew between stat and read
        return ParamFile(path=value, origin=origin,
                         problem=f"{value} has {len(data)} bytes, more than {FILE_PARAM_MAX_BYTES}"), None
    return ParamFile(path=value, origin=origin, sha256=_digest(data), size_bytes=len(data)), data


def resolve_param_file(value: str, roots: FileRoots) -> ParamFile:
    """The ``ParamFile`` of one parameter value: sha256 and size, or the ``problem`` that makes it unusable."""
    return _read(value, roots)[0]


@dataclass(frozen=True)
class ParamFiles:
    """The plan's ``file`` parameters (``records``, hashed into the plan) and the bytes read with them (``data``),
    handed to a kind that builds its program from CSV content (``reads_files = True``)."""

    records: Mapping[str, ParamFile]
    data: Mapping[str, bytes]

    def read(self, name: str) -> bytes:
        """The bytes of ``file`` parameter ``name``.

        Raises:
            CompileError: If the parameter has no usable file.
        """
        if name not in self.data:
            raise CompileError(f"no usable file parameter {name!r} was resolved for this plan")
        return self.data[name]


def resolve_param_files(recipe: Recipe, params: Mapping[str, Quantity], roots: FileRoots) -> ParamFiles:
    """``ParamFiles`` of every well-formed ``file`` parameter of ``recipe`` (malformed values are left to
    R-PARAM-01)."""
    records: dict[str, ParamFile] = {}
    data: dict[str, bytes] = {}
    for name, spec in recipe.params.items():
        quantity = params.get(name)
        if spec.type != "file" or quantity is None or file_param_origin(quantity.value) is None:
            continue
        records[name], content = _read(str(quantity.value), roots)
        if content is not None:
            data[name] = content
    return ParamFiles(records, data)
