"""The hardware deferrals (blueprint v2 7.6 "What cannot be done without the hardware") with their ATVs, and the
bring-up stages that settle each: the stage files' ``TODO(verify)`` lines (``tests/skills/test_bringup_stages.py``) and
the roadmap's M12 table (``tests/adapters/test_docs_v2.py``) both follow these tables."""

from __future__ import annotations

DEFERRED_ITEMS = {  # blueprint v2 7.6 "What cannot be done without the hardware (the only deferrals)" -> its ATVs
    1: ("ATV-13", "ATV-14"), 2: ("ATV-18",), 3: (), 4: ("ATV-10", "ATV-1", "ATV-23"), 5: ("ATV-15", "ATV-16", "ATV-17"),
    6: ("ATV-28",), 7: ("ATV-21",), 8: (), 9: ("ATV-20",), 10: (), 11: (), 12: ("ATV-4", "ATV-7", "ATV-8", "ATV-11",
                                                                                   "ATV-25"), 13: (), 14: (),
}

RESOLVED_ITEMS = {14}
"""7.6 items no stage settles any more: 14 (Windows CI) ran on ``windows-latest`` after the owner allowed the push
(OD-4); the roadmap's M12 table marks it resolved (v2.1 WP21.6)."""

STAGE_DEFERRED = {
    "S0": {11}, "L0": {1, 2, 3, 4, 5, 6, 12}, "L1": {1, 3, 4, 8, 10}, "L2": {3, 8}, "L3": {3}, "L4": {6, 11, 12},
    "L5": {3, 8}, "L6": {3, 6, 7}, "L7": {2, 3, 6, 9, 13}, "L8": {1, 5, 8, 9, 10, 13}, "L9": {7, 8, 10, 13},
    "L10": {11, 12},
}
"""Which 7.6 items each stage verifies on hardware (its ``TODO(verify)`` line; the roadmap's M12 table repeats it).
v2.1 (WP21.6): L0 records ASU/SCUU presence (6), L1 the per-call bus cost (1, ``bus_overhead``), L9 the correction
drift over days (7, ``correction_drift``)."""
