# Roadmap

Where the project stands and what comes next; updated at milestone boundaries. Everything up to v3 is closed: the
whole station runs on the simulator, with harness acceptance on Codex and Claude Code. The finished milestones,
their releases and the decisions behind them: [design/README.md](design/README.md). **No code path has run against
a real instrument yet** — that is M12, the owner's session.

## M12 — Hardware session (owner)

The owner at the lab PC with the instrument, then one developer work package per module on the Mac. Nothing below
can be done or faked without the hardware.

1. **First session** = session 0, deployment steps D1–D12 ([deployment-windows.md](deployment-windows.md)
   §"First session"): install the prerequisites (WGFMU library A.03.00 or later, x64), clone, `uv sync --frozen`,
   the local configuration (`config init --visa`, no instrument contact), wire the harness, `uv run b1500 update`
   until `Ready.`, the interactive checks; recorded in the step ledger.
2. **Bring-up S0–L10** with the coding agent in nine more sessions ("Use skill b1500-bringup and continue the
   hardware bring-up from the current stage."; [hardware-bringup.md](hardware-bringup.md) §"Sessions": L7 and L8
   before L6, L9 in two sessions): every step through `uv run b1500 bringup next` and `bringup done` (the ledger),
   draft records reviewed into `validation/hw/`, fixtures into `tests/fixtures/hw/`, transferred with the session's
   runs, the day's audit and the case drafts (OD30-9). A code defect found there ends its session; the fix comes from
   the Mac, and `main` takes bring-up fixes only until M12 ends ([maintainer.md](maintainer.md) §"During M12").
3. **Developer work packages per module** on the Mac: fixture parser tests, simulator recalibration from the
   measured floors and devices, the recorded outcomes, recipe promotions to `hw_validated`.

M12 ends when every stage is signed or signed with exceptions (each exception named in the L10 record),
`$env:B1500_HW = "1"; uv run pytest -m hardware` passes on the lab PC and the records and fixtures are committed. A
deferred step that can never pass on this station is an owner-accepted exception only through the owner's file
`validation/hw/exceptions/<step>.yaml`: its stage is `signed_with_exceptions`, never plain `signed`, and its recipes
stay `sim_validated` ([hardware-bringup.md](hardware-bringup.md) §"After L10").

What the hardware session settles, and where (each stage file names the steps that settle its own facts in a
`TODO(verify)[<step ids>]` line):

| Hardware fact | Settled at |
|---|---|
| 1 GPIB address, terminations, timeouts, VISA vendor; exclusive lock vs library session (ATV-14); per-call open cost (ATV-13) | L0, L1, L8 |
| 2 real `UNT?` (slots 8–10, B1511A or B), firmware; ERMOD/ERSSP after power-on and device clear (ATV-18; no tool sends `*RST`) | L0, L7 |
| 3 real data blocks of every family as fixtures; the `ERRX?` success text | L0, L1, L2, L3, L5, L6, L7 |
| 4 interlock bit (v1 ATV-10); `LOP?` as the verification (v1 ATV-1, ATV-23) | L0, L1 |
| 5 `wgfmu.dll` install, version, load (ATV-15, ATV-16), error codes, readback timing, RSU switching, bandwidth (ATV-17) | L0, L8 |
| 6 16440A wiring map, SCUU/ASU presence (ATV-28) | L0, L4, L6, L7 |
| 7 MFCMU correction values, phase compensation, drift (ATV-21) | L6, L9 |
| 8 noise floors per module, range and integration; settling; simulator noise calibration | L1, L2, L5, L8, L9 |
| 9 SPGU pulse fidelity into real loads, overshoot, SER (ATV-20); WGFMU fast-IV timing | L7, L8 |
| 10 self-test/calibration durations; auto-calibration over hours | L1, L8, L9 |
| 11 EasyEXPERT golden comparisons; every `hw_validated` promotion | S0, L4, L10 |
| 12 harness facts on the lab PC (v1 ATV-4, ATV-7, ATV-8, ATV-11; ATV-25) | L0, L4, L10 |
| 13 real device physics behind defaults and tolerances (FeFET kinetics, IGZO drift, RTN statistics; left blank in the knowledge files and cards, each blank marked for a bring-up step, an owner question or a citation) | L7, L8, L9 |
| 14 Windows CI (only without the push) | resolved: the CI runs on `windows-latest` since the owner allowed the push (OD-4); no stage |

## Next

1. **M12 at the lab PC** (above): the first session, then the bring-up S0–L10 with the agent, each step named by
   `uv run b1500 bringup next` and recorded by `uv run b1500 bringup done`. The lab clone runs at least the code
   the hardware session needs; `uv run b1500 update` brings it to the current `main`.
2. **After M12, on the Mac:** one developer work package per module from the reviewed records and fixtures (item 3
   above); the results of M12 go to [design/README.md](design/README.md) when it closes.
