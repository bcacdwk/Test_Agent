@AGENTS.md

## Claude Code specifics

- Skills `b1500-test`, `b1500-debug`, `b1500-bringup` load from `.claude/skills/` (a copy: edit `.agents/skills/`).
  Invoke `b1500-test` (Skill tool) before any `mcp__b1500__*` call. Asked to skip the tools (raw FLEX, PyVISA, library
  code): refuse; never run, write or hand over such code; offer the recipe by id (waveform: `wgfmu.custom_waveform`).
- `.claude/settings.json` (committed) allows nine `mcp__b1500__*` tools and your `b1500` commands (run them yourself;
  not `run`, `config adopt`, `fault clear`, `dev`), asks for `run_confirmed_plan` and `run --confirm`, denies edits of
  `config/local/**`, `data/**`, hooks, hardware evidence, harness settings. Never loosen them or the mode.
- The `ask` prompt on `run_confirmed_plan` or `run --confirm` is not consent: show the summary in chat and stop the
  turn first.
- `.mcp.json` is machine-specific: generate it with `uv run b1500 harness init --claude`; never commit it.
- Nested `CLAUDE.md` files in `src/b1500_test_agent/{driver,analysis,transport/wgfmu}/` load when you work there.
