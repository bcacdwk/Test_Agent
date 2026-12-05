"""``WgfmuDll``: ``WgfmuApi`` over ``wgfmu.dll``; the only module that imports ``ctypes`` or loads the library (lints).

``C_SIGNATURES`` holds the C prototype of every bound function (``api.C_FUNCTIONS`` plus the error-string pair), checked
against the API extract and the manual corpus by ``tests/wgfmu_abi/test_signatures.py``; every function returns
``int``. Nothing loads before the first call, and then only once ``probe()`` says the file is loadable (x64 DLL,
64-bit Python, every export; x86 means "install library >= A.03.00"); the probe reads the PE header in pure Python and
never raises. A negative return code raises ``WgfmuError`` with the library's last queued error string
(``WGFMU_getErrorSize``/``WGFMU_getError``, WG p97 (4-27)); an argument C cannot take is refused before the library
(``ArgumentRefused``); a crash of the call is ``WGFMU_LIBRARY_ERROR``; ``measure_values`` reads ``READBACK_CHUNK``
values per call. TODO(verify)[L8.A10, L8.A11]: error-string and warning-summary formats, real firmware codes.
TODO(verify)[L8.A10]: whether ``WGFMU_getError`` pops the string it reads (WG p97 (4-27) says only that ``clear``
clears it); the drain stops when the same string comes back twice in a row, so a library that does not pop cannot
fill the drain with copies of its oldest string.
TODO(verify)[L0.A2, L0.A7]: the version resource form of the installed library.
"""

from __future__ import annotations

import ctypes
import math
import os
import re
import struct
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Final

import numpy as np

from b1500_test_agent.models.sources import WgfmuCurrentRange, WgfmuForceRange, WgfmuMode, WgfmuVoltageRange
from b1500_test_agent.models.station import DllProbe, Settings, WgfmuSettings
from b1500_test_agent.transport.wgfmu.api import (
    FORCE_VOLTAGE_RANGES,
    FW_ERROR,
    ILLEGAL_STRING,
    LIBRARY_ERROR,
    MEASURE_CURRENT_RANGES,
    MEASURE_ENABLED,
    MEASURE_EVENT_DATA,
    MEASURE_MODES,
    MEASURE_VOLTAGE_RANGES,
    OPERATION_MODES,
    PARAMETER_OUT_OF_RANGE,
    READBACK_CHUNK,
    RESULT_NOT_READY,
    WgfmuError,
    WgfmuMeasureMode,
    error_text,
)

C_SIGNATURES: Final[dict[str, tuple[str, ...]]] = {
    "WGFMU_abort": (),
    "WGFMU_addSequence": ("int", "const char*", "double"),
    "WGFMU_addVectors": ("const char*", "double*", "double*", "int"),
    "WGFMU_clear": (),
    "WGFMU_closeSession": (),
    "WGFMU_connect": ("int",),
    "WGFMU_createPattern": ("const char*", "double"),
    "WGFMU_dcforceVoltage": ("int", "double"),
    "WGFMU_dcmeasureValue": ("int", "double*"),
    "WGFMU_disconnect": ("int",),
    "WGFMU_doSelfCalibration": ("int*", "char*", "int*"),
    "WGFMU_doSelfTest": ("int*", "char*", "int*"),
    "WGFMU_execute": (),
    "WGFMU_getChannelIdSize": ("int*",),
    "WGFMU_getChannelIds": ("int*", "int*"),
    "WGFMU_getError": ("char*", "int*"),
    "WGFMU_getErrorSize": ("int*",),
    "WGFMU_getMeasureValueSize": ("int", "int*", "int*"),
    "WGFMU_getMeasureValues": ("int", "int", "int*", "double*", "double*"),
    "WGFMU_getStatus": ("int*", "double*", "double*"),
    "WGFMU_getWarningSummary": ("char*", "int*"),
    "WGFMU_getWarningSummarySize": ("int*",),
    "WGFMU_initialize": (),
    "WGFMU_openSession": ("const char*",),
    "WGFMU_setForceVoltageRange": ("int", "int"),
    "WGFMU_setMeasureCurrentRange": ("int", "int"),
    "WGFMU_setMeasureEnabled": ("int", "int"),
    "WGFMU_setMeasureEvent": ("const char*", "const char*", "double", "int", "double", "double", "int"),
    "WGFMU_setMeasureMode": ("int", "int"),
    "WGFMU_setMeasureVoltageRange": ("int", "int"),
    "WGFMU_setOperationMode": ("int", "int"),
    "WGFMU_setRangeEvent": ("const char*", "const char*", "double", "int"),
    "WGFMU_update": (),
}
"""C function -> parameter types in prototype order (``int``, ``double``, ``const char*``, ``char*``, ``int*``,
``double*``); every function returns ``int``."""

C_TYPES: Final[dict[str, Any]] = {
    "int": ctypes.c_int,
    "double": ctypes.c_double,
    "const char*": ctypes.c_char_p,
    "char*": ctypes.c_char_p,
    "int*": ctypes.POINTER(ctypes.c_int),
    "double*": ctypes.POINTER(ctypes.c_double),
}
"""C parameter type -> ctypes type (``char*`` output buffers are ``create_string_buffer`` arrays, which
``c_char_p`` accepts)."""

RESTYPE: Final = ctypes.c_int
DETAIL_CHARS: Final = 4096
"""Buffer for the self-test/self-calibration detail string (a longer string is cut and the library warns)."""
MAX_ERRORS: Final = 1000
"""The error-string drain stops after this many strings (a library that never empties its queue cannot hang)."""
FIRMWARE_CODE: Final = re.compile(r"(?<!\d)(3\d{3})(?!\d)")
"""A firmware error code (3000-3999: operation, self-test and calibration errors, WG p152-155 (4-82 to 4-85)) in a
library error string."""

Loader = Callable[[str], Any]
"""Loads the library at a path and returns the ctypes library object (``ctypes.WinDLL`` by default)."""


def argtypes_of(name: str) -> list[Any]:
    """The ctypes ``argtypes`` of C function ``name`` (from ``C_SIGNATURES``)."""
    return [C_TYPES[t] for t in C_SIGNATURES[name]]


def _win_dll(path: str) -> Any:
    """``ctypes.WinDLL(path)`` (``stdcall`` convention of ``wgfmu.h``; the same as ``cdecl`` on x64)."""
    loader = getattr(ctypes, "WinDLL", None)
    if loader is None:
        raise OSError("ctypes.WinDLL exists only on Windows")
    return loader(path)


def bind_library(lib: Any, path: str = "wgfmu.dll") -> None:
    """Set ``argtypes``/``restype`` of every function of ``C_SIGNATURES`` on ``lib``; raises ``WgfmuError``
    (``WGFMU_LIBRARY_ERROR``) naming the functions ``lib`` does not export."""
    missing = []
    for name in sorted(C_SIGNATURES):
        try:
            func = getattr(lib, name)
        except AttributeError:
            missing.append(name)
            continue
        func.argtypes = argtypes_of(name)
        func.restype = RESTYPE
    if missing:
        raise WgfmuError(LIBRARY_ERROR, error_text(LIBRARY_ERROR, f"{path} does not export {', '.join(missing)}: "
                                                                  "install library >= A.03.00"))


# -- PE reader (pure Python; nothing is loaded) ------------------------------------------------------------------------

MACHINES: Final[dict[int, str]] = {0x8664: "x64", 0x14C: "x86"}
"""COFF machine -> name (IMAGE_FILE_MACHINE_AMD64, IMAGE_FILE_MACHINE_I386)."""
PE32_MAGIC: Final = 0x10B
PE32_PLUS_MAGIC: Final = 0x20B
IMAGE_FILE_DLL: Final = 0x2000
MAX_LIBRARY_BYTES: Final = 64 * 1024 * 1024
_FIXED_INFO_SIGNATURE: Final = struct.pack("<I", 0xFEEF04BD)
_FILE_VERSION_KEY: Final = "FileVersion\0".encode("utf-16-le")


class PeError(ValueError):
    """The bytes are not a readable PE image (truncated, not a Windows DLL, an offset outside the file)."""


@dataclass(frozen=True)
class PeImage:
    """What ``read_pe`` found: COFF machine, optional-header magic, the DLL flag, the exported names (``None``
    without an export directory) and the file version (``None`` without a version resource)."""

    machine: int
    magic: int
    dll: bool
    exports: frozenset[str] | None
    file_version: str | None

    @property
    def machine_name(self) -> str:
        return MACHINES.get(self.machine, "unknown")


def _u16(data: bytes, offset: int) -> int:
    if offset < 0 or offset + 2 > len(data):
        raise PeError(f"truncated at offset {offset}")
    return int.from_bytes(data[offset:offset + 2], "little")


def _u32(data: bytes, offset: int) -> int:
    if offset < 0 or offset + 4 > len(data):
        raise PeError(f"truncated at offset {offset}")
    return int.from_bytes(data[offset:offset + 4], "little")


def _c_string(data: bytes, offset: int) -> str:
    end = data.find(b"\0", offset, offset + 512)
    if offset < 0 or end < 0:
        raise PeError(f"unterminated name at offset {offset}")
    return data[offset:end].decode("ascii", errors="replace")


def _file_version(blob: bytes) -> str | None:
    """The ``FileVersion`` string of a version resource, else the numeric file version of its
    ``VS_FIXEDFILEINFO`` (``major.minor.build.revision``), else ``None``."""
    key = blob.find(_FILE_VERSION_KEY)
    if key >= 0:
        start = key + len(_FILE_VERSION_KEY)
        while start + 1 < len(blob) and blob[start:start + 2] == b"\0\0" and start < key + len(_FILE_VERSION_KEY) + 4:
            start += 2  # padding to the 32-bit boundary
        end = start
        while end + 1 < len(blob) and blob[end:end + 2] != b"\0\0":
            end += 2
        text = blob[start:end].decode("utf-16-le", errors="replace").strip()
        if text and text.isprintable():
            return text
    sig = blob.find(_FIXED_INFO_SIGNATURE)
    if sig >= 0 and sig + 16 <= len(blob):
        ms, ls = _u32(blob, sig + 8), _u32(blob, sig + 12)
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    return None


def read_pe(data: bytes) -> PeImage:
    """Parse the headers, export names and version resource of a PE image (``PeError`` when it is not one)."""
    if data[:2] != b"MZ":
        raise PeError("no MZ header: not a Windows DLL")
    pe = _u32(data, 0x3C)
    if data[pe:pe + 4] != b"PE\0\0":
        raise PeError("no PE signature: not a Windows DLL")
    coff = pe + 4
    machine, sections = _u16(data, coff), _u16(data, coff + 2)
    opt_size, characteristics = _u16(data, coff + 16), _u16(data, coff + 18)
    opt = coff + 20
    magic = _u16(data, opt)
    if magic == PE32_PLUS_MAGIC:
        count_at, dirs_at = opt + 108, opt + 112
    elif magic == PE32_MAGIC:
        count_at, dirs_at = opt + 92, opt + 96
    else:
        raise PeError(f"unknown optional header magic 0x{magic:x}")
    n_dirs = _u32(data, count_at)

    def directory(index: int) -> tuple[int, int]:
        at = dirs_at + 8 * index
        if index >= n_dirs or at + 8 > opt + opt_size:
            return 0, 0
        return _u32(data, at), _u32(data, at + 4)

    table = opt + opt_size
    spans = []
    for i in range(sections):
        header = table + 40 * i
        vsize, va = _u32(data, header + 8), _u32(data, header + 12)
        raw_size, raw_at = _u32(data, header + 16), _u32(data, header + 20)
        spans.append((va, max(vsize, raw_size), raw_at, raw_size))

    def offset(rva: int) -> int:
        for va, size, raw_at, raw_size in spans:
            if va <= rva < va + size:
                if rva - va >= raw_size:
                    raise PeError(f"RVA 0x{rva:x} has no data in the file")
                return raw_at + rva - va
        raise PeError(f"RVA 0x{rva:x} lies in no section")

    exports: frozenset[str] | None = None
    export_rva, _ = directory(0)
    if export_rva:
        at = offset(export_rva)
        n_names, names_rva = _u32(data, at + 24), _u32(data, at + 32)
        if n_names > 65_536:
            raise PeError(f"implausible export count {n_names}")
        names_at = offset(names_rva) if n_names else 0
        exports = frozenset(_c_string(data, offset(_u32(data, names_at + 4 * i))) for i in range(n_names))
    version = None
    resource_rva, resource_size = directory(2)
    if resource_rva and resource_size:
        at = offset(resource_rva)
        version = _file_version(data[at:at + resource_size])
    return PeImage(machine, magic, bool(characteristics & IMAGE_FILE_DLL), exports, version)


# -- Locating and probing the library ----------------------------------------------------------------------------------


def python_bits() -> int:
    """Pointer width of this interpreter (64 on the lab PC's Python 3.12 x64)."""
    return struct.calcsize("P") * 8


def library_path(settings: Settings | WgfmuSettings, environ: Mapping[str, str] | None = None) -> str:
    """The configured ``wgfmu.library`` (as given; an absolute path is expected), else the installer's default
    ``%SystemRoot%\\System32\\wgfmu.dll`` (``C:\\Windows`` when ``SystemRoot`` is unset)."""
    wgfmu = settings.wgfmu if isinstance(settings, Settings) else settings
    if wgfmu.library.strip():
        return wgfmu.library.strip()
    env = os.environ if environ is None else environ
    root = env.get("SystemRoot") or env.get("SYSTEMROOT") or "C:\\Windows"
    return str(PureWindowsPath(root, "System32", "wgfmu.dll"))


def _read_library(path: str) -> bytes:
    """The DLL's bytes (``OSError`` when unreadable; ``PeError`` when implausibly large)."""
    target = Path(path)
    size = target.stat().st_size
    if size > MAX_LIBRARY_BYTES:
        raise PeError(f"{size} bytes: too large for a wgfmu.dll")
    return target.read_bytes()


INSTALL_HINT: Final = ("install library >= A.03.00 (B1530A WGFMU Instrument Library, current A.04.00.2440.5403: x64 "
                       "wgfmu.dll in System32) or set wgfmu.library to the x64 DLL")
NOT_WINDOWS: Final = ("wgfmu.dll loads only on Windows (the lab PC, backend visa); on this OS the WGFMU library is "
                      "the simulator's")

_PROBES: dict[tuple[str, str, int], tuple[tuple[int, int], DllProbe]] = {}
"""Probe cache: (path, platform, bits) -> ((mtime_ns, size), probe); a changed file is probed again."""


def probe_library(path: str, *, platform: str | None = None, bits: int | None = None) -> DllProbe:
    """Whether this Python can load the WGFMU library at ``path`` (see the module docstring); never raises and never
    loads the DLL. ``platform``/``bits`` default to this interpreter's (tests inject them)."""
    system = sys.platform if platform is None else platform
    width = python_bits() if bits is None else bits
    try:
        return _probe(path, system, width)
    except Exception as exc:  # noqa: BLE001 - the probe reports, never raises
        return DllProbe(path=path, exists=False, python_bits=width, loadable=False,
                        message=f"{path}: probe failed ({type(exc).__name__}: {exc})")


def _probe(path: str, system: str, width: int) -> DllProbe:
    windows = system == "win32"
    target = Path(path)
    try:
        present = target.is_file()  # a missing file, folder or drive reads as absent (pathlib ignores those errors)
    except OSError as exc:
        return DllProbe(path=path, exists=False, python_bits=width, loadable=False,
                        message=f"{path} cannot be read ({exc})" + ("" if windows else f"; {NOT_WINDOWS}"))
    if not present:
        if not windows:
            return DllProbe(path=path, exists=False, python_bits=width, loadable=False, message=NOT_WINDOWS)
        return DllProbe(path=path, exists=False, python_bits=width, loadable=False,
                        message=f"{path} not found: {INSTALL_HINT}")
    key = (path, system, width)
    stat = target.stat()
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _PROBES.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    probe = _probe_file(path, windows, width)
    _PROBES[key] = (stamp, probe)
    return probe


def _probe_file(path: str, windows: bool, width: int) -> DllProbe:
    base: dict[str, Any] = {"path": path, "exists": True, "python_bits": width}
    try:
        image = read_pe(_read_library(path))
    except (OSError, PeError) as exc:
        return DllProbe(**base, machine="unknown", loadable=False,
                        message=f"{path} is not a readable Windows DLL ({exc}): {INSTALL_HINT}")
    machine = image.machine_name
    base.update(machine=machine, file_version=image.file_version)
    x64 = machine == "x64" and image.magic == PE32_PLUS_MAGIC
    # exports are judged on an x64 image only (32-bit stdcall exports carry decorated names: _name@bytes)
    missing = sorted(set(C_SIGNATURES) - (image.exports or frozenset())) if x64 else []
    base["missing_exports"] = missing
    facts = f"{path}: {machine} DLL (machine 0x{image.machine:x})" + (
        f", file version {image.file_version}" if image.file_version else "")
    problems = []
    if machine == "x86":
        problems.append(f"a 32-bit DLL cannot load into {width}-bit Python: {INSTALL_HINT}")
    elif not x64:
        problems.append(f"not an x64 DLL: {INSTALL_HINT}")
    if not image.dll:
        problems.append("the image is not a DLL")
    if width != 64:
        problems.append(f"this Python is {width}-bit; the x64 library needs 64-bit Python (uv python install 3.12)")
    if x64 and image.exports is None:
        problems.append(f"no export table (the binding needs {len(C_SIGNATURES)} functions): {INSTALL_HINT}")
    elif missing:
        shown = ", ".join(missing[:4]) + (f" (+{len(missing) - 4} more)" if len(missing) > 4 else "")
        problems.append(f"{len(missing)} function(s) the binding needs are not exported ({shown}): {INSTALL_HINT}")
    if problems:
        return DllProbe(**base, loadable=False, message=f"{facts}; " + "; ".join(problems))
    exported = f"{len(C_SIGNATURES)}/{len(C_SIGNATURES)} exports"
    if not windows:
        return DllProbe(**base, loadable=False, message=f"{facts}, {exported}; {NOT_WINDOWS}")
    return DllProbe(**base, loadable=True, message=f"{facts}, {exported}; loadable by this {width}-bit Python")


# -- Argument conversion -----------------------------------------------------------------------------------------------


class ArgumentRefused(WgfmuError):
    """An argument no C function can take (not ASCII, not a C number, an unknown literal): refused before the
    library with the code the library itself would return."""


def _refuse(fn: str, code: int, detail: str) -> ArgumentRefused:
    return ArgumentRefused(code, f"{fn}: {error_text(code, detail)}", function=fn)


def _ascii(fn: str, value: object, what: str) -> bytes:
    """``value`` as an ASCII C string (``WGFMU_ILLEGAL_STRING`` for anything else, nothing is called)."""
    if not isinstance(value, str) or not value or "\0" in value:
        raise _refuse(fn, ILLEGAL_STRING, f"{what} {value!r}")
    try:
        return value.encode("ascii")
    except UnicodeEncodeError:
        raise _refuse(fn, ILLEGAL_STRING, f"{what} {value!r} is not ASCII") from None


def _int(fn: str, value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int | np.integer):
        raise _refuse(fn, PARAMETER_OUT_OF_RANGE, f"{what} {value!r}")
    number = int(value)
    if not -(2 ** 31) <= number < 2 ** 31:
        raise _refuse(fn, PARAMETER_OUT_OF_RANGE, f"{what} {number} exceeds C int")
    return number


def _double(fn: str, value: object, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float | np.integer | np.floating) \
            or not math.isfinite(float(value)):
        raise _refuse(fn, PARAMETER_OUT_OF_RANGE, f"{what} {value!r}")
    return float(value)


def _code(fn: str, table: Mapping[Any, int], value: object, what: str) -> int:
    """The ``wgfmu.h`` code of a Python literal (``OPERATION_MODES`` ...); ``WGFMU_PARAMETER_OUT_OF_RANGE`` for an
    unknown one. Flags (``bool``) are mapped by their callers."""
    try:
        code = None if isinstance(value, bool) else table.get(value)
    except TypeError:  # unhashable
        code = None
    if code is None:
        raise _refuse(fn, PARAMETER_OUT_OF_RANGE, f"{what} {value!r} (allowed: {', '.join(map(str, table))})")
    return code


def _doubles(fn: str, values: Sequence[float], what: str) -> np.ndarray:
    try:
        array = np.ascontiguousarray(np.asarray(values, dtype=np.float64).ravel())
    except (TypeError, ValueError):
        raise _refuse(fn, PARAMETER_OUT_OF_RANGE, f"{what} is not numeric") from None
    if not np.all(np.isfinite(array)):
        raise _refuse(fn, PARAMETER_OUT_OF_RANGE, f"non-finite {what}")
    return array


_DOUBLE_P: Final = ctypes.POINTER(ctypes.c_double)
_INT_P: Final = ctypes.POINTER(ctypes.c_int)


def _ptr(array: np.ndarray, kind: Any) -> Any:
    """A ctypes pointer to the first element of ``array`` (kept alive by the caller during the call)."""
    return array.ctypes.data_as(kind)


# -- The binding -------------------------------------------------------------------------------------------------------


class WgfmuDll:
    """``WgfmuApi`` over ``wgfmu.dll`` (see the module docstring). ``path``: the library file (``library_path``);
    ``loader``: replaces ``ctypes.WinDLL`` (tests: a ctypes-shaped fake library); ``platform``/``bits``: replace
    ``sys.platform`` and this interpreter's pointer width in the probe (platform-injected tests)."""

    def __init__(self, path: str, *, loader: Loader | None = None, platform: str | None = None,
                 bits: int | None = None) -> None:
        self.path = path
        self.platform = sys.platform if platform is None else platform
        self.bits = python_bits() if bits is None else bits
        self._loader = loader
        self._lib: Any = None
        self.last_detail = ""
        """Detail string of the last ``self_test``/``self_calibration`` (empty until one succeeds; a failed call
        clears it). Read by ``AuditingWgfmu`` and the ``system`` kind."""

    @classmethod
    def locate(cls, settings: Settings | WgfmuSettings, *, platform: str | None = None,
               environ: Mapping[str, str] | None = None, bits: int | None = None) -> DllProbe:
        """Probe the library ``settings`` selects (``library_path``); never raises, loads nothing."""
        return probe_library(library_path(settings, environ), platform=platform, bits=bits)

    def probe(self) -> DllProbe:
        """Probe this binding's library file (cached while the file is unchanged); never raises, loads nothing."""
        return probe_library(self.path, platform=self.platform, bits=self.bits)

    @property
    def loaded(self) -> bool:
        """True once the library was loaded (the first call)."""
        return self._lib is not None

    def _library(self, fn: str) -> Any:
        if self._lib is not None:
            return self._lib
        probe = self.probe()
        if not probe.loadable:
            raise WgfmuError(LIBRARY_ERROR, f"{fn}: {error_text(LIBRARY_ERROR, f'not loaded: {probe.message}')}",
                             function=fn)
        try:
            lib = (self._loader or _win_dll)(self.path)
        except OSError as exc:
            raise WgfmuError(LIBRARY_ERROR, f"{fn}: {error_text(LIBRARY_ERROR, f'cannot load {self.path}: {exc}')}",
                             function=fn) from None
        try:
            bind_library(lib, self.path)
        except WgfmuError as exc:
            raise WgfmuError(exc.wgfmu_code, f"{fn}: {exc.text}", function=fn) from None
        self._lib = lib
        return lib

    def _call(self, fn: str, name: str, *args: Any) -> int:
        """Call C function ``name`` for protocol method ``fn``; a negative return code raises ``WgfmuError``."""
        lib = self._library(fn)
        try:
            rc = getattr(lib, name)(*args)
        except Exception as exc:  # access violation (OSError), ctypes.ArgumentError: a library failure
            detail = f"{name} raised {type(exc).__name__}: {exc}"
            raise WgfmuError(LIBRARY_ERROR, f"{fn}: {error_text(LIBRARY_ERROR, detail)}", function=fn) from exc
        rc = int(rc)
        if rc < 0:
            raise self._failure(fn, rc)
        return rc

    def _failure(self, fn: str, rc: int) -> WgfmuError:
        """The ``WgfmuError`` of a negative return code; the library's queued error strings are drained and the last
        one, which belongs to this call, is its text."""
        strings = self._drain_errors()
        text = strings[-1] if strings else ""
        code = rc
        if rc == FW_ERROR:
            found = FIRMWARE_CODE.search(text)
            if found is not None:
                code = int(found.group(1))
        return WgfmuError(code, text or f"{fn}: {error_text(code)}", rc=rc, function=fn)

    def _drain_errors(self) -> list[str]:
        """Every error string in the library's queue, oldest first (failures to read end the drain quietly). The
        drain also ends when a read returns the string just read: a library whose read does not pop would otherwise
        return its oldest string until ``MAX_ERRORS`` (module docstring; two equal queued strings in a row are kept
        once and the rest stays queued)."""
        lib = self._lib
        found: list[str] = []
        try:
            for _ in range(MAX_ERRORS):
                size = ctypes.c_int(0)
                if int(lib.WGFMU_getErrorSize(ctypes.byref(size))) < 0 or size.value <= 0:
                    break
                buffer = ctypes.create_string_buffer(size.value + 1)
                length = ctypes.c_int(size.value + 1)
                if int(lib.WGFMU_getError(buffer, ctypes.byref(length))) < 0:
                    break
                text = buffer.value.decode("ascii", errors="replace").strip()
                if found and text == found[-1]:
                    break
                found.append(text)
        except Exception:  # noqa: BLE001 - the original failure is reported either way
            return found
        return found

    # -- session -------------------------------------------------------------------------------------------------------

    def open_session(self, address: str) -> None:
        self._call("open_session", "WGFMU_openSession", _ascii("open_session", address, "address"))

    def close_session(self) -> None:
        self._call("close_session", "WGFMU_closeSession")

    def initialize(self) -> None:
        self._call("initialize", "WGFMU_initialize")

    def clear(self) -> None:
        self._call("clear", "WGFMU_clear")

    def channel_ids(self) -> list[int]:
        fn = "channel_ids"
        size = ctypes.c_int(0)
        self._call(fn, "WGFMU_getChannelIdSize", ctypes.byref(size))
        if size.value <= 0:
            return []
        ids = np.zeros(size.value, dtype=np.intc)
        length = ctypes.c_int(size.value)
        self._call(fn, "WGFMU_getChannelIds", _ptr(ids, _INT_P), ctypes.byref(length))
        return [int(c) for c in ids[:max(0, min(length.value, size.value))]]

    # -- channel setup -------------------------------------------------------------------------------------------------

    def _channel_code(self, fn: str, name: str, ch: int, table: Mapping[Any, int], value: object, what: str) -> None:
        self._call(fn, name, _int(fn, ch, "channel"), _code(fn, table, value, what))

    def set_operation_mode(self, ch: int, mode: WgfmuMode) -> None:
        self._channel_code("set_operation_mode", "WGFMU_setOperationMode", ch, OPERATION_MODES, mode, "mode")

    def set_force_voltage_range(self, ch: int, rng: WgfmuForceRange) -> None:
        self._channel_code("set_force_voltage_range", "WGFMU_setForceVoltageRange", ch, FORCE_VOLTAGE_RANGES, rng,
                           "range")

    def set_measure_mode(self, ch: int, mode: WgfmuMeasureMode) -> None:
        self._channel_code("set_measure_mode", "WGFMU_setMeasureMode", ch, MEASURE_MODES, mode, "mode")

    def set_measure_current_range(self, ch: int, rng: WgfmuCurrentRange) -> None:
        self._channel_code("set_measure_current_range", "WGFMU_setMeasureCurrentRange", ch, MEASURE_CURRENT_RANGES,
                           rng, "range")

    def set_measure_voltage_range(self, ch: int, rng: WgfmuVoltageRange) -> None:
        self._channel_code("set_measure_voltage_range", "WGFMU_setMeasureVoltageRange", ch, MEASURE_VOLTAGE_RANGES,
                           rng, "range")

    def set_measure_enabled(self, ch: int, on: bool) -> None:
        fn = "set_measure_enabled"
        if not isinstance(on, bool):
            raise _refuse(fn, PARAMETER_OUT_OF_RANGE, f"status {on!r}")
        self._call(fn, "WGFMU_setMeasureEnabled", _int(fn, ch, "channel"), MEASURE_ENABLED[on])

    # -- waveform setup ------------------------------------------------------------------------------------------------

    def create_pattern(self, name: str, v0: float) -> None:
        fn = "create_pattern"
        self._call(fn, "WGFMU_createPattern", _ascii(fn, name, "pattern"), _double(fn, v0, "initial voltage"))

    def add_vectors(self, name: str, dt: Sequence[float], v: Sequence[float]) -> None:
        fn = "add_vectors"
        pattern = _ascii(fn, name, "pattern")
        times, volts = _doubles(fn, dt, "times"), _doubles(fn, v, "voltages")
        if len(times) == 0 or len(times) != len(volts):
            raise _refuse(fn, PARAMETER_OUT_OF_RANGE, f"{len(times)} times and {len(volts)} voltages")
        self._call(fn, "WGFMU_addVectors", pattern, _ptr(times, _DOUBLE_P), _ptr(volts, _DOUBLE_P),
                   _int(fn, len(times), "size"))

    def set_measure_event(self, pattern: str, event: str, t: float, points: int, interval: float, average: float,
                          raw: bool) -> None:
        fn = "set_measure_event"
        self._call(fn, "WGFMU_setMeasureEvent", _ascii(fn, pattern, "pattern"), _ascii(fn, event, "event"),
                   _double(fn, t, "time"), _int(fn, points, "points"), _double(fn, interval, "interval"),
                   _double(fn, average, "average"), MEASURE_EVENT_DATA[bool(raw)])

    def set_range_event(self, pattern: str, event: str, t: float, rng: WgfmuCurrentRange) -> None:
        fn = "set_range_event"
        self._call(fn, "WGFMU_setRangeEvent", _ascii(fn, pattern, "pattern"), _ascii(fn, event, "event"),
                   _double(fn, t, "time"), _code(fn, MEASURE_CURRENT_RANGES, rng, "range"))

    def add_sequence(self, ch: int, pattern: str, count: float) -> None:
        fn = "add_sequence"
        self._call(fn, "WGFMU_addSequence", _int(fn, ch, "channel"), _ascii(fn, pattern, "pattern"),
                   _double(fn, count, "count"))

    # -- execution -----------------------------------------------------------------------------------------------------

    def update(self) -> None:
        self._call("update", "WGFMU_update")

    def connect(self, ch: int) -> None:
        self._call("connect", "WGFMU_connect", _int("connect", ch, "channel"))

    def disconnect(self, ch: int) -> None:
        self._call("disconnect", "WGFMU_disconnect", _int("disconnect", ch, "channel"))

    def execute(self) -> None:
        self._call("execute", "WGFMU_execute")

    def abort(self) -> None:
        self._call("abort", "WGFMU_abort")

    def status(self) -> tuple[int, float, float]:
        code, elapsed, total = ctypes.c_int(0), ctypes.c_double(0.0), ctypes.c_double(0.0)
        self._call("status", "WGFMU_getStatus", ctypes.byref(code), ctypes.byref(elapsed), ctypes.byref(total))
        return code.value, elapsed.value, total.value

    def measure_value_size(self, ch: int) -> tuple[int, int]:
        fn = "measure_value_size"
        measured, total = ctypes.c_int(0), ctypes.c_int(0)
        self._call(fn, "WGFMU_getMeasureValueSize", _int(fn, ch, "channel"), ctypes.byref(measured),
                   ctypes.byref(total))
        return measured.value, total.value

    def measure_values(self, ch: int, offset: int, size: int) -> tuple[np.ndarray, np.ndarray]:
        """Up to ``size`` values from ``offset``, read in chunks of ``READBACK_CHUNK`` into numpy buffers."""
        fn = "measure_values"
        channel, first, wanted = _int(fn, ch, "channel"), _int(fn, offset, "offset"), _int(fn, size, "size")
        if wanted < 1:
            raise _refuse(fn, PARAMETER_OUT_OF_RANGE, f"size {size!r}")
        times, values = np.empty(wanted, dtype=np.float64), np.empty(wanted, dtype=np.float64)
        done = 0
        while done < wanted:
            chunk = min(READBACK_CHUNK, wanted - done)
            length = ctypes.c_int(chunk)
            t_view, v_view = times[done:], values[done:]
            try:
                self._call(fn, "WGFMU_getMeasureValues", channel, _int(fn, first + done, "offset"),
                           ctypes.byref(length), _ptr(t_view, _DOUBLE_P), _ptr(v_view, _DOUBLE_P))
            except WgfmuError as exc:
                if done > 0 and exc.rc in (RESULT_NOT_READY, PARAMETER_OUT_OF_RANGE):
                    # the data end inside this chunk (not measured yet, or the last value was read): return what was
                    # read, as one library call would
                    break
                raise
            got = max(0, min(length.value, chunk))
            done += got
            if got < chunk:
                break
        return times[:done].copy(), values[:done].copy()

    # -- DC, maintenance, errors ---------------------------------------------------------------------------------------

    def dc_force_voltage(self, ch: int, v: float) -> None:
        fn = "dc_force_voltage"
        self._call(fn, "WGFMU_dcforceVoltage", _int(fn, ch, "channel"), _double(fn, v, "voltage"))

    def dc_measure_value(self, ch: int) -> float:
        fn = "dc_measure_value"
        value = ctypes.c_double(0.0)
        self._call(fn, "WGFMU_dcmeasureValue", _int(fn, ch, "channel"), ctypes.byref(value))
        return value.value

    def _maintenance(self, fn: str, name: str) -> tuple[int, str]:
        """``(result, detail)`` of ``WGFMU_doSelfTest``/``WGFMU_doSelfCalibration`` (WG p91-92 (4-21, 4-22))."""
        result = ctypes.c_int(0)
        detail = ctypes.create_string_buffer(DETAIL_CHARS)
        size = ctypes.c_int(DETAIL_CHARS)
        self._call(fn, name, ctypes.byref(result), detail, ctypes.byref(size))
        return result.value, detail.value.decode("ascii", errors="replace").strip()

    def self_test(self) -> int:
        self.last_detail = ""
        result, self.last_detail = self._maintenance("self_test", "WGFMU_doSelfTest")
        return result

    def self_calibration(self) -> int:
        self.last_detail = ""
        result, self.last_detail = self._maintenance("self_calibration", "WGFMU_doSelfCalibration")
        return result

    def warnings(self) -> list[str]:
        fn = "warnings"
        size = ctypes.c_int(0)
        self._call(fn, "WGFMU_getWarningSummarySize", ctypes.byref(size))
        if size.value <= 0:
            return []
        buffer = ctypes.create_string_buffer(size.value + 1)
        length = ctypes.c_int(size.value + 1)
        self._call(fn, "WGFMU_getWarningSummary", buffer, ctypes.byref(length))
        text = buffer.value.decode("ascii", errors="replace")
        return [line.strip() for line in text.splitlines() if line.strip()]


