"""The lab fixtures (``tests/fixtures/lab/``) are well formed and anonymized: the FLEX transcripts parse into manual
mnemonics, the Id-Vg curve is one anonymized 61-point curve, the wave sample is the library sample."""

from __future__ import annotations

import itertools
import re
from pathlib import Path

import pytest
import yaml

from b1500_test_agent.transport.sim import flex as simflex
from tests.support.lab_fixtures import (
    LAB_DIR,
    READ,
    REAL_IDVG,
    SEQUENCES,
    load_sequence,
    real_idvg,
    real_idvg_header,
)

ROOT = Path(__file__).resolve().parents[2]
SUMMARY = ROOT / "references" / "manuals" / "structured" / "b1500a-command-summary.yaml"


def manual_mnemonics() -> set[str]:
    data = yaml.safe_load(SUMMARY.read_text(encoding="utf-8"))
    names = {record["command"] for record in data["commands"]}
    for group in data["grouped_command_index"]:
        names.update(group["commands"])
    return names


@pytest.mark.parametrize("name", SEQUENCES)
def test_transcript_parses_and_every_command_is_a_manual_mnemonic(name: str) -> None:
    sequence = load_sequence(name)
    assert sequence.source.startswith("lwp/matlab_B1500/") and sequence.configuration
    assert any("code-derived command list" in note for note in sequence.notes)
    known = manual_mnemonics()
    for step in sequence.steps:
        assert step.file.endswith(".m") and step.line_numbers(), step
        if step.command == READ:
            continue
        parsed = simflex.parse_command(step.command)
        assert parsed.mnemonic == step.mnemonic and parsed.mnemonic in known, step
        assert step.command == step.command.strip() and ";" not in step.command  # one command per line


def test_the_transcripts_hold_the_lab_pitfalls_the_kernel_designs_out() -> None:
    """The lab pitfalls, as the lab code shows them: ``*RST`` before every setup, ``ERSSP`` without
    ``ERMOD 1``, ``ERRX?`` checked for ``+0,`` only, no ``CL`` after the SPGU, the 100 mA drain compliance."""
    idvg, ivt, spgu = (load_sequence(n) for n in SEQUENCES)
    for sequence in (idvg, ivt):
        assert "*RST" in [s.mnemonic for s in sequence.steps]
        errx = next(s for s in sequence.steps if s.mnemonic == "ERRX?")
        assert "'+0,'" in errx.remark
    mnemonics = [s.mnemonic for s in idvg.steps]
    assert mnemonics.index("ERSSP") < mnemonics.index("*RST") and "ERMOD" not in mnemonics
    assert "DV 4,0,0.1,0.1" in idvg.writes()  # drain at 0.1 V with 100 mA compliance
    assert [s.mnemonic for s in spgu.steps][-1] == "SPP" and "CL" not in [s.mnemonic for s in spgu.steps]
    assert any("no CL follows" in note for note in spgu.notes)


def test_the_real_curve_is_one_anonymized_61_point_id_vg() -> None:
    header = real_idvg_header()
    assert header[-1] == "InstrumentID: B1500A,A.06.02.2023.0401"  # IDN model + firmware only
    text = REAL_IDVG.read_text(encoding="utf-8")
    assert "Agilent" not in text and "Keysight" not in text and not re.search(r"20\d\d-\d\d-\d\d|\d{8}_\d{6}", text)
    table = real_idvg()
    assert list(table.columns) == ["V_G", "I_D", "I_G", "V_D", "V_S"] and len(table) == 61
    assert table["V_G"].iloc[0] == -2 and table["V_G"].iloc[-1] == 2
    assert set(table["V_D"]) == {0.1} and set(table["V_S"]) == {0}
    assert table["I_D"].iloc[-1] == pytest.approx(4.1855e-7)  # on current at Vg 2 V
    assert table["I_D"][table["V_G"] <= -0.9].abs().max() < 2.5e-12  # off state at the pA floor


def wave_rows(path: Path) -> list[str]:
    """The data rows of a waveform CSV (``#`` comments and the one ``time_s,level_v`` header dropped)."""
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    return lines[1:] if lines and not lines[0][:1].isdigit() else lines


def test_the_wave_sample_is_the_library_sample() -> None:
    """``wave_sample.csv`` (the second lwp-derived sample) holds 200 waveform rows (time 0 first, the 10 ns
    grid) and ``recipes/waveforms/lwp_sample.csv`` carries the same rows into the waveform library."""
    rows = wave_rows(LAB_DIR / "wave_sample.csv")
    assert len(rows) == 200 and rows[0] == "0,0"
    assert rows == wave_rows(ROOT / "recipes" / "waveforms" / "lwp_sample.csv")
    times = [float(r.split(",")[0]) for r in rows]
    assert all(b > a for a, b in itertools.pairwise(times))
    assert all(abs(t / 1e-8 - round(t / 1e-8)) < 1e-6 for t in times)
