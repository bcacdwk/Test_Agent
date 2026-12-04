"""File primitives shared by every layer (a leaf: it imports no other package module): atomic writes, reads, removal,
locked line appends, JSONL line reads, file digests and the host name.

An atomic write goes to a temporary file in the target's folder and is published with ``os.replace`` (``exclusive``:
only if the target does not exist yet), so a reader sees the old or the new file, never a partial one. Windows: a sync
client, the indexer or a scanner may hold a file open for a moment; there a ``PermissionError`` of a replace, rename,
unlink or open for reading is retried for up to ``RETRY_BUDGET_S`` (``retrying``); on POSIX it is raised at once
(``_WINDOWS`` selects the branch; tests inject it).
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


def retrying(action: Callable[[], _T]) -> _T:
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
        retrying(lambda: os.rename(tmp, path))  # never replaces an existing file on Windows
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
    """Write ``content`` to ``path`` atomically: the bytes, or what the callable writes into the binary temporary
    file it is given (``mkstemp`` in the target's folder, ``.<name>.<random>.tmp``: no two writers share it, a state
    glob never matches it, the target keeps its owner-only POSIX mode). Nothing is published when the write raises;
    the temporary file is removed on every path out. ``exclusive`` publishes with ``os.link`` on POSIX, ``os.rename``
    on Windows.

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
            retrying(lambda: os.replace(tmp, path))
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
    is retried. Raises ``FileNotFoundError`` at once when the file does not exist."""
    return retrying(lambda: Path(path).open("rb"))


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
    with retrying(lambda: Path(path).open(encoding=encoding)) as handle:
        return handle.read()


def read_json(path: Path) -> Any:
    """The JSON value in the UTF-8 file ``path`` (``read_text``, then ``json.loads``).

    Raises:
        ValueError: The bytes are not UTF-8 (``UnicodeDecodeError``) or not JSON (``json.JSONDecodeError``).
    """
    return json.loads(read_text(path))


def remove_file(path: Path) -> None:
    """Delete ``path`` if it exists (on Windows a ``PermissionError`` is retried)."""
    retrying(lambda: Path(path).unlink(missing_ok=True))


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
    """The non-empty lines of the line file ``path``: split at ``\\n`` only (``str.splitlines`` would also split at
    U+2028 and the other Unicode boundaries JSON keeps inside a line), a trailing ``\\r`` removed, each line decoded
    as UTF-8 on its own; a line that is not UTF-8 (torn by a killed writer) is skipped.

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
