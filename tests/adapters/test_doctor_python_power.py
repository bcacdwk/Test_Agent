"""``b1500 doctor``'s ``python`` (64-bit) and ``power plan`` checks; the ``powercfg`` answers are illustrative English
and translated layouts (the parser reads only the hexadecimal values, the last two being the AC and DC index)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from b1500_test_agent.deploy import doctor


def test_a_32_bit_interpreter_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    assert doctor.check_python().status == "PASS"
    monkeypatch.setattr(doctor, "struct", SimpleNamespace(calcsize=lambda _fmt: 4))
    check = doctor.check_python()
    assert check.status == "FAIL" and "64-bit interpreter is required" in check.detail


# -- power plan ------------------------------------------------------------------------------------------------------

SLEEP_EN = """Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)
  Subgroup GUID: 238c9fa8-0aad-41ed-83f4-97be242c8f20  (Sleep)
    GUID Alias: SUB_SLEEP
    Power Setting GUID: 29f6c1db-86da-48c5-9fdb-f2b67b1f44da  (Sleep after)
      GUID Alias: STANDBYIDLE
      Minimum Possible Setting: 0x00000000
      Maximum Possible Setting: 0xffffffff
      Possible Settings increment: 0x00000001
      Possible Settings units: Seconds
    Current AC Power Setting Index: 0x{ac:08x}
    Current DC Power Setting Index: 0x00000384
"""
SLEEP_ZH = """电源方案 GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (平衡)
  子组 GUID: 238c9fa8-0aad-41ed-83f4-97be242c8f20  (睡眠)
    电源设置 GUID: 9d7815a6-7ee4-497e-8888-515a05f02364  (在此时间后休眠)
      最小可能的设置: 0x00000000
      最大可能的设置: 0xffffffff
      可能的设置增量: 0x00000001
      可能的设置单位: 秒
    当前交流电源设置索引: 0x{ac:08x}
    当前直流电源设置索引: 0x00002a30
"""
USB_EN = """Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)
  Subgroup GUID: 2a737441-1930-4402-8d77-b2bebba308a3  (USB settings)
    Power Setting GUID: 48e6b7a6-50f5-4782-a5d4-53bb8f07e226  (USB selective suspend setting)
      Possible Setting Index: 000
      Possible Setting Friendly Name: Disabled
      Possible Setting Index: 001
      Possible Setting Friendly Name: Enabled
    Current AC Power Setting Index: 0x{ac:08x}
    Current DC Power Setting Index: 0x00000001
"""


def test_the_ac_index_is_the_next_to_last_value_whatever_the_language() -> None:
    assert doctor.power_index(SLEEP_EN.format(ac=1800)) == 1800
    assert doctor.power_index(SLEEP_ZH.format(ac=0)) == 0
    assert doctor.power_index(USB_EN.format(ac=1)) == 1
    assert doctor.power_index("The power scheme, subgroup or setting specified does not exist.") is None
    assert doctor.power_index("Current AC Power Setting Index: 0x00000000") is None


class FakePowercfg:
    """Answers ``powercfg /query SCHEME_CURRENT <subgroup> <setting>`` from a table by setting GUID."""

    def __init__(self, answers: dict[str, tuple[int | None, str]]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> tuple[int | None, str]:
        self.calls.append(argv)
        return self.answers.get(argv[-1], (1, "The power scheme, subgroup or setting specified does not exist."))


def _answers(sleep: int, hibernate: int, usb: int) -> dict[str, tuple[int | None, str]]:
    (_, _, s), (_, _, h), (_, _, u) = doctor.POWER_SETTINGS
    return {s: (0, SLEEP_EN.format(ac=sleep)), h: (0, SLEEP_ZH.format(ac=hibernate)), u: (0, USB_EN.format(ac=usb))}


def test_off_windows_the_check_does_not_apply() -> None:
    def never(argv: list[str]) -> tuple[int | None, str]:
        raise AssertionError(argv)

    check = doctor.check_power_plan(windows=False, run=never)
    assert check.status == "PASS" and "not applicable" in check.detail


def test_a_plan_that_never_sleeps_passes_and_only_queries() -> None:
    run = FakePowercfg(_answers(0, 0, 0))
    check = doctor.check_power_plan(windows=True, run=run)
    assert check.status == "PASS"
    assert check.detail == "on AC power: sleep off; hibernate off; USB selective suspend off"
    assert run.calls == [["powercfg", "/query", "SCHEME_CURRENT", group, setting]
                         for _, group, setting in doctor.POWER_SETTINGS]


@pytest.mark.parametrize(("sleep", "hibernate", "usb", "named"), [
    (1800, 0, 0, "sleep after 1800 s"),
    (0, 10800, 0, "hibernate after 10800 s"),
    (0, 0, 1, "USB selective suspend enabled"),
])
def test_sleep_hibernate_or_usb_suspend_on_ac_warn_with_the_fix(sleep: int, hibernate: int, usb: int,
                                                                 named: str) -> None:
    check = doctor.check_power_plan(windows=True, run=FakePowercfg(_answers(sleep, hibernate, usb)))
    assert check.status == "WARN" and named in check.detail and doctor.POWER_FIX in check.detail
    assert check.detail.startswith("on AC power: ")


def test_a_setting_that_cannot_be_read_is_named_never_guessed() -> None:
    answers = _answers(0, 0, 0)
    del answers[doctor.POWER_SETTINGS[1][2]]
    partly = doctor.check_power_plan(windows=True, run=FakePowercfg(answers))
    assert partly.status == "WARN" and partly.detail.endswith("; cannot read hibernate")

    def broken(argv: list[str]) -> tuple[int | None, str]:
        return None, "powercfg not found"

    nothing = doctor.check_power_plan(windows=True, run=broken)
    assert nothing.status == "WARN" and nothing.detail.startswith("cannot read the active power plan")
