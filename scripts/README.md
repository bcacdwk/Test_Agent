# Scripts

- `hooks/b1500_guard.py`: Claude Code `PreToolUse` guard hook wired in `.claude/settings.json`, run as
  `python -I -B -S`; standard library only, reads the hook JSON on stdin, exits 2 to block. It must stay
  the only file in `hooks/` and equal to its committed version: `b1500 harness init --check`, `b1500 doctor` and
  `b1500 update` check both, and agents may not edit the folder (deny rule and the hook itself).

Maintainer commands are `b1500 dev ...` ([docs/maintainer.md](../docs/maintainer.md)); manual extraction is
`b1500 manual build` ([docs/manuals.md](../docs/manuals.md)).
