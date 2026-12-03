"""``b1500 dev lint-skills`` (``lint``) and ``b1500 dev gen-index`` (``index``, ``questions``).

The lint checks the canonical skills of a root with the repository layout (the repository or a fixture tree): skill
layout and frontmatter, size budgets (``budgets``), links and anchors (``links``), test cards and their example plans
validated on the simulator (``cards``, ``params``), the card-recipe graph, the bring-up stage files and
``steps.yaml`` (``stages``), debug cases (``cases``), manual citations (``citations``), ``b1500`` commands
(``commands``) and blank markers (``markers``). Every problem is one ``LintProblem`` (code, file, line, message); the
command exits 0 iff there is none. Each module's docstring states its rules.
"""

from b1500_test_agent.devtools.skills.lint import format_report, lint_skills

__all__ = ["format_report", "lint_skills"]
