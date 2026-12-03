"""File primitives shared by every layer: atomic file writes, file reads, file removal, locked line appends, line
reads, file digests and the host name. A leaf of the package (it imports no other package module), so the session,
the archive, the analysis, the catalog, the service and the maintainer tools use one implementation each.

- ``atomic_write`` (``atomic_write_json`` for JSON, ``atomic_write_text`` for UTF-8 text): the bytes go to a
  temporary file of its own in the target's
  folder (``tempfile.mkstemp``, named ``.<name>.<random>.tmp``: no two writers share it, threads of one process
  included, and a state glob such as ``*.json`` or ``inflight-*`` never matches it; on POSIX it has ``mkstemp``'s
  owner-only mode, which the target keeps), then replaces the target with ``os.replace``, so a reader sees the old or
  the new file, never a partial one: a write that fails half way (a full disk, an I/O error) publishes nothing. With
  ``exclusive=True`` the file is published only if the target does not exist yet (``FileExistsError`` otherwise):
  ``os.link`` on POSIX (``os.replace`` after an existence check where the file system has no hard links),
  ``os.rename`` on Windows; a crash before the publish leaves no target. The temporary file is removed on every path
  out, interrupts included; one left by a killed process is recognised by ``is_temp_name``. The content is either
  bytes or a callable that writes into the (binary) temporary file, so large files (run tables) stream.
- ``read_bytes``, ``read_text``, ``read_json`` and ``open_read`` (a binary stream for ``numpy.load`` and
  ``pandas.read_csv``): read a file that another thread or process may be publishing, replacing or removing at the
  same moment (the Windows paragraph below). ``read_text`` behaves as ``Path.read_text`` (universal newlines); a
  missing file raises ``FileNotFoundError`` and bytes that do not decode raise ``UnicodeDecodeError`` at once, as
  with ``Path``, so a caller handles a missing or corrupt file as it would there.
- ``remove_file``: delete a file if it exists.
- ``append_line``: append one line (UTF-8, ``\\n``) under an inter-process file lock (``filelock``; the operating
  system releases it when the holder dies). The line may be computed under the lock (a callable), so a writer can
  derive it from the file's current content, e.g. the next id, or write nothing (the callable returns ``None``, e.g.
  a line the file holds already). A torn last line left by a killed writer is closed first, so the new line is well
  formed; readers skip the torn one.
- ``read_lines``: the lines of a line file (JSONL) split at ``\\n`` only, each decoded on its own; a line that is
  not UTF-8 (a multi-byte character torn by a killed writer or a power cut, a non-UTF-8 editor save) is skipped, so
  one bad byte never makes the whole file unreadable. ``str.splitlines`` is not used: it also splits at U+2028,
  U+2029, U+0085 and the other Unicode line boundaries, which JSON written with ``ensure_ascii=False`` keeps inside a
  line.
- ``sha256_file``: streaming sha256 of a file.
- ``host_name``: this machine's host name.

Windows: a sync client (OneDrive), the search indexer or an antivirus scanner may hold a file open for a moment, and
``os.replace``, ``os.rename`` and ``unlink`` then fail with ``PermissionError`` (sharing violation). The other way
round, opening a file for reading fails the same way while another thread or process replaces, renames into place
or deletes it (a ``get_run`` reading ``progress.json`` while the run publishes the next one). There these calls,
and every open of the readers and of ``read_lines`` and ``sha256_file``, are retried with a growing pause for up to
``RETRY_BUDGET_S`` seconds. On POSIX a ``PermissionError`` is a real permission problem and is raised at once.
``_WINDOWS`` selects the branch (tests inject it).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import socket
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO, TypeVar

import filelock

TEMP_SUFFIX = ".tmp"
"""Suffix of every temporary file ``atomic_write`` creates (``.<name>.<random>.tmp``)."""
LOCK_SUFFIX = ".lock"
"""Suffix of the default lock file of ``append_line`` (``<name>.lock`` beside the file)."""
RETRY_BUDGET_S = 2.0
"""Windows: how long a ``PermissionError`` of ``os.replace``/``os.rename``/``unlink`` or of an open for reading is
retried."""
APPEND_LOCK_TIMEOUT_S = 10.0
"""How long ``append_line`` waits for its file lock (``filelock.Timeout``, an ``OSError``, after that)."""

_WINDOWS = os.name == "nt"
_FIRST_PAUSE_S = 0.01
_MAX_PAUSE_S = 0.2
_CHUNK = 1 << 20

_T = TypeVar("_T")


def _retrying(action: Callable[[], _T]) -> _T:
    """Run ``action``; on Windows retry its ``PermissionError`` with a doubling pause (10 ms up to 200 ms) until
    ``RETRY_BUDGET_S`` has passed, then raise the last one. On POSIX one attempt."""
    if not _WINDOWS:
        return action()
    deadline = time.monotonic() + RETRY_BUDGET_S
    pause = _FIRST_PAUSE_S
    while True:
        try:
            return action()
        except PermissionError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(pause, remaining))
            pause = min(pause * 2, _MAX_PAUSE_S)


def is_temp_name(name: str) -> bool:
    """True for the name of a temporary file of ``atomic_write`` (``.<name>.<random>.tmp``)."""
    return name.startswith(".") and name.endswith(TEMP_SUFFIX)


def _publish_new(tmp: Path, path: Path) -> None:
    """Give the complete file ``tmp`` the name ``path`` atomically, only if ``path`` does not exist yet."""
    if _WINDOWS:
        _retrying(lambda: os.rename(tmp, path))  # never replaces an existing file on Windows
        return
    try:
        os.link(tmp, path)  # a second name for the complete file; refuses an existing one
    except FileExistsError:
        raise
    except OSError:
        # no hard links on this file system (e.g. FAT, some network shares): still atomic, exclusive up to the race
        # of two publishers of one file within this check
        if os.path.lexists(path):
            raise FileExistsError(f"{path} exists") from None
        os.replace(tmp, path)


def atomic_write(path: Path, content: bytes | Callable[[BinaryIO], object], *, exclusive: bool = False) -> None:
    """Write ``content`` to ``path`` atomically (module docstring): the bytes, or what the callable writes into the
    binary temporary file it is given. Nothing is published when the write raises.

    Raises:
        FileExistsError: With ``exclusive``, when ``path`` exists already (it is left unchanged).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=TEMP_SUFFIX)
    tmp = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream:
            if callable(content):
                content(stream)
            else:
                stream.write(content)
        if exclusive:
            _publish_new(tmp, path)
        else:
            _retrying(lambda: os.replace(tmp, path))
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def atomic_write_json(path: Path, data: Any, *, exclusive: bool = False) -> None:
    """Write ``data`` as UTF-8 JSON (indent 1, ``\\n`` line ends) to ``path`` atomically (``atomic_write``).

    Raises:
        FileExistsError: With ``exclusive``, when ``path`` exists already (it is left unchanged).
    """
    atomic_write(path, (json.dumps(data, ensure_ascii=False, indent=1) + "\n").encode("utf-8"), exclusive=exclusive)


def atomic_write_text(path: Path, text: str, *, exclusive: bool = False) -> None:
    """Write ``text`` as UTF-8 to ``path`` atomically (``atomic_write``). The characters are written as given: no
    line-end translation on any platform (a caller that wants LF line ends normalises ``text`` first).

    Raises:
        FileExistsError: With ``exclusive``, when ``path`` exists already (it is left unchanged).
    """
    atomic_write(path, text.encode("utf-8"), exclusive=exclusive)


def open_read(path: Path) -> BinaryIO:
    """``path`` opened for reading in binary mode (the caller closes it); on Windows a ``PermissionError`` of the open
    is retried (module docstring). Raises ``FileNotFoundError`` at once when the file does not exist."""
    return _retrying(lambda: Path(path).open("rb"))


def read_bytes(path: Path) -> bytes:
    """The bytes of ``path`` (``Path.read_bytes``; on Windows a ``PermissionError`` of the open is retried)."""
    with open_read(path) as handle:
        return handle.read()


def read_text(path: Path, encoding: str = "utf-8") -> str:
    """The text of ``path`` (``Path.read_text``: decoded with ``encoding``, universal newlines; on Windows a
    ``PermissionError`` of the open is retried).

    Raises:
        UnicodeDecodeError: The bytes are not ``encoding`` (a ``ValueError``; not retried).
    """
    with _retrying(lambda: Path(path).open(encoding=encoding)) as handle:
        return handle.read()


def read_json(path: Path) -> Any:
    """The JSON value in the UTF-8 file ``path`` (``read_text``, then ``json.loads``).

    Raises:
        ValueError: The bytes are not UTF-8 (``UnicodeDecodeError``) or not JSON (``json.JSONDecodeError``).
    """
    return json.loads(read_text(path))


def remove_file(path: Path) -> None:
    """Delete ``path`` if it exists (on Windows a ``PermissionError`` is retried, module docstring)."""
    _retrying(lambda: Path(path).unlink(missing_ok=True))


def append_line(path: Path, line: str | Callable[[], str | None], *, lock_path: Path | None = None,
                timeout_s: float = APPEND_LOCK_TIMEOUT_S) -> str | None:
    """Append one line to ``path`` (UTF-8, ``\\n``) while holding the file lock ``lock_path`` (default
    ``<path>.lock``) and return the line written (without its ``\\n``).

    ``line`` may be a callable: it is called under the lock (so it can read ``path``) and returns the line, or
    ``None`` to write nothing (``append_line`` then returns ``None``). A torn last line (no final ``\\n``, a writer
    killed mid-line) is closed with a ``\\n`` before the new line.

    Raises:
        ValueError: The line contains a line break.
        filelock.Timeout: The lock was not free within ``timeout_s`` (an ``OSError``; nothing written).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = filelock.FileLock(lock_path if lock_path is not None else path.with_name(path.name + LOCK_SUFFIX),
                             timeout=timeout_s, fallback_to_soft=False)
    with lock:
        text = line() if callable(line) else line
        if text is None:
            return None
        if "\n" in text or "\r" in text:
            raise ValueError("append_line writes exactly one line: the text must not contain a line break")
        data = (text + "\n").encode("utf-8")
        try:
            with path.open("rb") as existing:
                if existing.seek(0, os.SEEK_END) > 0:
                    existing.seek(-1, os.SEEK_END)
                    if existing.read(1) != b"\n":
                        data = b"\n" + data
        except FileNotFoundError:
            pass
        with path.open("ab") as stream:
            stream.write(data)
    return text


def read_lines(path: Path) -> list[str]:
    """The non-empty lines of the line file ``path`` (module docstring): split at ``\\n`` only, a trailing ``\\r``
    removed, each line decoded as UTF-8 on its own; a line that is not UTF-8 is skipped (the file is read with
    ``read_bytes``).

    Raises:
        OSError: The file cannot be read (``FileNotFoundError`` when it does not exist).
    """
    lines = []
    for raw in read_bytes(path).split(b"\n"):
        try:
            text = raw.removesuffix(b"\r").decode("utf-8")
        except UnicodeDecodeError:
            continue
        if text:
            lines.append(text)
    return lines


def sha256_file(path: Path) -> str:
    """Streaming sha256 (hex) of the file ``path`` (opened with ``open_read``)."""
    digest = hashlib.sha256()
    with open_read(path) as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def host_name() -> str:
    """This machine's host name (``unknown`` when it cannot be determined)."""
    try:
        return socket.gethostname() or "unknown"
    except OSError:
        return "unknown"
