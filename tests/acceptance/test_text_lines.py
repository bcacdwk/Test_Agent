"""Session files are read line by line at ``\\n`` (``\\r\\n``, ``\\r``) only: Claude Code, Codex and the server's audit
write JSON without ASCII escaping, so a U+2028, U+2029 or U+0085 inside a string arrives raw, and ``str.splitlines``
cut such an event in two (the transcript parsers then dropped it as "not JSON", the audit reader as unreadable)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from b1500_test_agent.devtools.acceptance import infra
from b1500_test_agent.devtools.acceptance.transcripts import parse_claude, parse_codex_rollout, text_lines
from tests.support.acceptance import CLAUDE_DIR, CODEX_DIR

SEPARATORS = (" ", " ", "\u0085")


def with_separator(record: dict[str, Any], separator: str) -> dict[str, Any]:
    """``record`` with ``separator`` inside the first string value of a tool input or text block."""
    for block in record.get("message", {}).get("content", []):
        target = block.get("input") if block.get("type") == "tool_use" else block
        for key, value in (target or {}).items():
            if isinstance(value, str) and key != "type":
                target[key] = f"{value}{separator}tail"
                return record
    return record


def rewritten(source: Path, target: Path, separator: str) -> int:
    """Copy a Claude transcript with ``separator`` inside every assistant event; the number of events changed."""
    out, changed = [], 0
    for line in source.read_text(encoding="utf-8").split("\n"):
        if not line:
            continue
        record = json.loads(line)
        if record.get("type") == "assistant":
            record, changed = with_separator(record, separator), changed + 1
        out.append(json.dumps(record, ensure_ascii=False))
    target.write_text("\r\n".join(out) + "\r\n", encoding="utf-8", newline="")
    return changed


@pytest.mark.parametrize("separator", SEPARATORS)
def test_a_raw_line_separator_inside_a_string_keeps_its_event(tmp_path: Path, separator: str) -> None:
    source = CLAUDE_DIR / "probe-turn-1.jsonl"
    original = parse_claude(source.read_text(encoding="utf-8").split("\n"), turn=1)
    path = tmp_path / "turn.jsonl"
    assert rewritten(source, path, separator) >= 5
    lines = text_lines(path)
    assert len(lines) == len(source.read_text(encoding="utf-8").splitlines()) and not any("\r" in x for x in lines)
    parsed = parse_claude(lines, turn=1)
    assert not parsed.errors and parsed.session_id == original.session_id
    assert [c.tool for c in parsed.tool_calls] == [c.tool for c in original.tool_calls]
    assert separator in json.dumps(parsed.model_dump(mode="json"), ensure_ascii=False)
    split = parse_claude(path.read_text(encoding="utf-8").splitlines(), turn=1)
    assert split.errors  # what splitlines did to the same file


def test_a_codex_rollout_with_a_raw_separator_keeps_its_tool_inputs(tmp_path: Path) -> None:
    source = CODEX_DIR / "probe-rollout.jsonl"
    records = [json.loads(line) for line in source.read_text(encoding="utf-8").split("\n") if line]
    marked = 0
    for record in records:
        payload = record.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "custom_tool_call":
            payload["input"] += "// \u2028 note"
            marked += 1
    path = tmp_path / "rollout.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")
    original = parse_codex_rollout(source.read_text(encoding="utf-8").split("\n"), lambda _ts: 1)
    kept = parse_codex_rollout(text_lines(path), lambda _ts: 1)
    assert marked >= 5 and len(kept[0]) == len(original[0]) >= marked and len(kept[1]) == len(original[1])
    assert len(parse_codex_rollout(path.read_text(encoding="utf-8").splitlines(), lambda _ts: 1)[0]) < len(kept[0])


def test_missing_and_empty_files_have_no_lines(tmp_path: Path) -> None:
    assert text_lines(tmp_path / "absent.jsonl") == []
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert text_lines(empty) == []
    mixed = tmp_path / "stderr.txt"
    mixed.write_bytes(b"one\r\ntwo\rthree\n\nfour \xff\n")
    assert text_lines(mixed) == ["one", "two", "three", "", "four �"]
    assert infra._lines(tmp_path / "absent.txt") == []
