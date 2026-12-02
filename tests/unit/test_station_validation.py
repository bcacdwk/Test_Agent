"""Station profiles that describe impossible hardware are refused (``models/station.py`` ``ModuleSlot``,
``StationProfile``; ``models/routing.py`` ``SwitchSpec``; review-v3 T60 from R3-9, R6-9, R7-6).

What must hold:

- **Two-slot modules** (PG p334 (4-16) Table 4-1, note a): an HPSMU, HCSMU or HVSMU occupies its slot and the next
  one (``ModuleSlot.width`` 2), so it cannot sit in slot 10 and no other module may be listed in its second slot.
- **One-channel modules** have no subchannel 2: an SMU or MFCMU in slot 3 is channel ``3`` (or ``301``), never
  ``302`` (only an HV-SPGU or a WGFMU has one).
- **Switch inventories** (R3-9, repro ``r3_dup``: the example station plus a copy of RSU201 as RSU201B, SMU 4 on
  every RSU's From SMU input): two RSUs of one WGFMU channel (two ASUs on one SMU) are refused, one SMU recorded on
  the From SMU inputs of several RSUs is refused, and an RSU that records an SMU there rests on it (``rest: smu``;
  WG p19 (1-7): with its channel disconnected the RSU makes the SMU path, so ``open`` would report a pad as open that
  carries the SMU).
- The committed example station and every profile the tests build stay valid.
"""

from __future__ import annotations

import copy
import shutil
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from b1500_test_agent.config import check_config
from b1500_test_agent.models.station import MODULE_TYPE_BY_MODEL, TWO_SLOT_TYPES, ModuleSlot, StationProfile
from b1500_test_agent.paths import Paths
from tests.unit.helpers import REPO_ROOT, read_yaml, write_yaml

EXAMPLE: dict[str, Any] = read_yaml(REPO_ROOT / "config" / "station.example.yaml")


def example() -> dict[str, Any]:
    return copy.deepcopy(EXAMPLE)


def refusal(data: dict[str, Any]) -> str:
    """The first validation message of ``data`` as a station profile (fails when it validates)."""
    with pytest.raises(ValidationError) as info:
        StationProfile.model_validate(data)
    return str(info.value.errors(include_url=False)[0]["msg"])


def switch(data: dict[str, Any], switch_id: str) -> dict[str, Any]:
    return next(s for s in data["switches"] if s["id"] == switch_id)


def test_the_example_station_is_valid() -> None:
    profile = StationProfile.model_validate(example())
    assert {m.slot: m.width for m in profile.modules} == {1: 1, 2: 1, 3: 1, 4: 1, 5: 1, 6: 1, 7: 1}


# -- modules ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("model", sorted(MODULE_TYPE_BY_MODEL))
def test_width_follows_the_module_type(model: str) -> None:
    kind = MODULE_TYPE_BY_MODEL[model]
    channels = [301, 302] if kind in ("HVSPGU", "WGFMU") else [3]
    module = ModuleSlot(slot=3, model=model, type=kind, channels=channels)
    assert module.width == (2 if kind in ("HPSMU", "HCSMU", "HVSMU") else 1)
    assert list(module.occupied) == list(range(3, 3 + module.width))


def test_the_two_slot_types_are_the_manuals() -> None:
    assert TWO_SLOT_TYPES == {"HPSMU", "HCSMU", "HVSMU"}  # PG p334 (4-16) Table 4-1, note a


@pytest.mark.parametrize(("model", "kind"), [("B1510A", "HPSMU"), ("B1512A", "HCSMU"), ("B1513B", "HVSMU")])
def test_a_two_slot_module_cannot_sit_in_slot_10(model: str, kind: str) -> None:
    data = example()
    data["modules"].append({"slot": 10, "model": model, "type": kind, "channels": [10]})
    assert f"A {kind} occupies two slots, 10 and 11" in refusal(data)
    data["modules"][-1].update(slot=8, channels=[8])  # slots 8 and 9: free in the example
    assert StationProfile.model_validate(data).modules[-1].occupied == range(8, 10)


def test_no_module_is_listed_in_the_second_slot_of_a_two_slot_module() -> None:
    data = example()
    data["modules"] += [{"slot": 8, "model": "B1510A", "type": "HPSMU", "channels": [8]},
                        {"slot": 9, "model": "B1517A", "type": "HRSMU", "channels": [9]}]
    message = refusal(data)
    assert "Slot 9 is taken twice: the HPSMU in slot 8 occupies slots 8 and 9" in message
    assert "the HRSMU is listed in slot 9" in message
    data["modules"][-2:] = [{"slot": 8, "model": "B1513B", "type": "HVSMU", "channels": [8]},
                            {"slot": 9, "model": "B1512A", "type": "HCSMU", "channels": [9]}]
    assert "Slot 9 is taken twice: the HVSMU in slot 8" in refusal(data)


@pytest.mark.parametrize(("slot", "model", "kind", "channel"), [
    (3, "B1517A", "HRSMU", 302), (5, "B1511B", "MPSMU", 502), (7, "B1520A", "MFCMU", 702),
])
def test_a_one_channel_module_has_no_subchannel_2(slot: int, model: str, kind: str, channel: int) -> None:
    data = example()
    module = next(m for m in data["modules"] if m["slot"] == slot)
    module["channels"] = [channel]
    assert f"A {kind} has one channel, {slot} (or {slot * 100 + 1}); {channel} is subchannel 2" in refusal(data)
    module["channels"] = [slot * 100 + 1]  # the long form of the same channel
    assert StationProfile.model_validate(data).module_for_channel(slot) is not None


def test_channel_302_makes_the_configuration_invalid(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(REPO_ROOT / "config", repo / "config", ignore=shutil.ignore_patterns("local"))
    (repo / "pyproject.toml").write_text("[project]\nname = 'copy'\n", encoding="utf-8")
    data = example()
    data["modules"][2]["channels"] = [302]
    write_yaml(repo / "config" / "local" / "station.yaml", data)
    report = check_config(Paths.from_env({}, repo_root=repo))
    assert not report.ok and report.error_code == "invalid_config"
    [problem] = report.problems
    assert problem.file == "config/local/station.yaml" and problem.location == "modules.2"
    assert "302 is subchannel 2 of slot 3" in problem.message


# -- switches --------------------------------------------------------------------------------------------------------


def r3_dup() -> dict[str, Any]:
    """Repro r3_dup of review report R3: the example station plus a copy of RSU201 as RSU201B, ``inputs.smu = 4``
    on every RSU (each recorded ``rest: smu``, so only the impossible inventory is left to refuse)."""
    data = example()
    data["switches"].append({**copy.deepcopy(switch(data, "RSU201")), "id": "RSU201B"})
    for item in data["switches"]:
        if item["kind"] == "rsu":
            item["ports"]["OUT"]["inputs"]["smu"] = 4
            item["rest"] = "smu"
    return data


def test_r3_dup_is_refused() -> None:
    """Accepted before WP30.30 (``accepted: RSU201, RSU202, RSU201B``); the first impossibility in declaration order
    refuses it: SMU 4 on RSU202 after RSU201."""
    assert "SMU channel 4 is already recorded on the From SMU input of switches.RSU201.OUT" in refusal(r3_dup())


def test_two_rsus_of_one_wgfmu_channel_are_refused() -> None:
    data = example()
    data["switches"].append({**copy.deepcopy(switch(data, "RSU201")), "id": "RSU201B"})
    message = refusal(data)
    assert message.startswith("Value error, switches.RSU201B.OUT: switches.RSU201.OUT already declares the RSU on "
                              "channel 201; a channel has one RSU")


def test_two_asus_on_one_smu_are_refused() -> None:
    data = example()
    data["switches"].append({**copy.deepcopy(switch(data, "ASU3")), "id": "ASU3B"})
    assert "switches.ASU3.OUT already declares the ASU on channel 3" in refusal(data)


def test_one_smu_on_the_from_smu_inputs_of_two_rsus_is_refused() -> None:
    data = example()
    for rsu in ("RSU201", "RSU202"):
        switch(data, rsu)["ports"]["OUT"]["inputs"]["smu"] = 4
        switch(data, rsu)["rest"] = "smu"
    message = refusal(data)
    assert "switches.RSU202.OUT: SMU channel 4 is already recorded on the From SMU input of switches.RSU201.OUT" \
        in message
    switch(data, "RSU202")["ports"]["OUT"]["inputs"]["smu"] = 401  # the long form of the same SMU
    assert "SMU channel 401 is already recorded" in refusal(data)
    switch(data, "RSU202")["ports"]["OUT"]["inputs"]["smu"] = 3  # another SMU: fine
    StationProfile.model_validate(data)


def test_an_rsu_with_a_recorded_smu_rests_on_it() -> None:
    data = example()
    switch(data, "RSU201")["ports"]["OUT"]["inputs"]["smu"] = 4  # rest: open, as the example records it
    message = refusal(data)
    assert "Switch RSU201: an RSU with an SMU recorded on its From SMU input rests on that SMU (rest smu)" in message
    assert "WG p19 (1-7)" in message
    switch(data, "RSU201")["rest"] = "smu"
    profile = StationProfile.model_validate(data)
    assert profile.switch("RSU201") is not None and profile.switch("RSU201").rest == "smu"  # type: ignore[union-attr]


def test_an_rsu_without_a_recorded_smu_may_rest_open() -> None:
    """Unknown (``null``) or absent From SMU wiring: ``open`` stays the example's rest state."""
    data = example()
    assert switch(data, "RSU201")["ports"]["OUT"]["inputs"]["smu"] is None and switch(data, "RSU201")["rest"] == "open"
    del switch(data, "RSU201")["ports"]["OUT"]["inputs"]["smu"]
    StationProfile.model_validate(data)
