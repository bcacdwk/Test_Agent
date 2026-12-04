"""The built-in rules, one module per family, imported in table order (= registration order = finding order).

Thresholds come only from config, recipe ranges and the code tables (``driver/modules.py``, the code ceiling); limits
compare magnitudes and are exclusive (a value equal to its limit passes). Every voltage/current check runs over the
plan's ``CompiledEnvelope``, what the ``OutputGuard`` enforces, never over the raw request. Live-state rules also run
at ``plan`` when a snapshot is supplied; they only block or warn, so the summary depends on config alone. R-QUAL-*
(``quality_findings``) classifies status letters after a run (``RulesEngine.quality``), not in a phase.
"""

from collections.abc import Sequence

from b1500_test_agent.models.plan import RuleFinding

# isort: split
# Import order = registration order = finding order (the rule table); "isort: split" keeps it.
from b1500_test_agent.rules.builtin import core as core

# isort: split
from b1500_test_agent.rules.builtin import limits as limits

# isort: split
from b1500_test_agent.rules.builtin import run as run

# isort: split
from b1500_test_agent.rules.builtin import pulse as pulse

# isort: split
from b1500_test_agent.rules.builtin import route as route

# isort: split
from b1500_test_agent.rules.builtin import cmu as cmu

# isort: split
from b1500_test_agent.rules.builtin.cmu import correction_next_steps
from b1500_test_agent.rules.builtin.common import COMPLIANCE_SETTING, VOLTAGE_COMPLIANCE_SETTING, measure_range_a
from b1500_test_agent.rules.builtin.core import FAULT_NEXT_STEP
from b1500_test_agent.rules.builtin.limits import interlock_errors
from b1500_test_agent.rules.builtin.run import cmu_status_letter, quality_findings, wgfmu_status_letter

__all__ = [
    "COMPLIANCE_SETTING",
    "VOLTAGE_COMPLIANCE_SETTING",
    "cmu_status_letter",
    "interlock_errors",
    "measure_range_a",
    "quality_findings",
    "refusal_steps",
    "wgfmu_status_letter",
]

BLOCKED_STEP = ("explain the blocking findings and offer an in-envelope alternative; only a human edits "
                "config/local/")


def refusal_steps(findings: Sequence[RuleFinding]) -> list[str]:
    """Next steps of a blocked plan or run: ``FAULT_NEXT_STEP`` for an R-FAULT-01 block, else ``BLOCKED_STEP``; then
    the correction step of an R-CORR-01 block."""
    fault = any(f.rule_id == "R-FAULT-01" and f.severity == "block" for f in findings)
    return [FAULT_NEXT_STEP if fault else BLOCKED_STEP, *correction_next_steps(findings)]
