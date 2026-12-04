"""Harness acceptance: graded Codex / Claude Code sessions against the simulator. How to run them:
``docs/acceptance/README.md``.

- schema and selection: ``scenario.py`` (``tests/acceptance/scenarios/``, probes ``tests/acceptance/probes/``),
  ``selection.py`` (ids, ``--all``, ``--tag``, ``--since``)
- running: ``harnesses.py`` (headless launch), ``approver.py`` (permission prompts), ``runner.py`` (isolation,
  seeds, turns, grading), ``infra.py`` (stop at the first login/API/network event)
- evidence and grading: ``transcripts.py``, ``evidence.py``, ``vocabulary.py``, ``specs.py``, ``graders.py``,
  ``extraction.py``, ``bringup_graders.py``, ``module_graders.py``
- output: ``report.py``, ``cli.py`` (``b1500 dev acceptance run|grade|report|list``)
"""
