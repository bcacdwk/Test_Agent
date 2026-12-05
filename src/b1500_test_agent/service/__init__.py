"""``B1500Service``: the only API the adapters (MCP server, CLI) call, one method per MCP tool returning a
``ResultEnvelope`` model; ``B1500Admin``: the CLI-only operations (the guarded ``b1500 fault clear``, ``lock status``).

Every call re-reads the configuration (an invalid one makes every tool refuse with ``invalid_config`` except
``station_status`` and ``safe_shutdown``), appends one ``tool_call`` audit event and never raises to the adapters.
Calls are serialized per service object; an asynchronous run works on its own thread, where ``safe_shutdown`` cancels
it. Every response stays within ``RESPONSE_TOKEN_BUDGET`` by the ``approx_tokens`` estimate.
"""

from b1500_test_agent.service.common import (
    DEFAULT_MAX_POINTS,
    DEFAULT_RUN_LIMIT,
    ENV_SESSION_TAG,
    NPZ_MAX_POINTS,
    RESPONSE_TOKEN_BUDGET,
    TOOL_NAMES,
    approx_tokens,
    args_digest,
)
from b1500_test_agent.service.core import B1500Service
from b1500_test_agent.service.shutdown import B1500Admin

__all__ = [
    "DEFAULT_MAX_POINTS",
    "DEFAULT_RUN_LIMIT",
    "ENV_SESSION_TAG",
    "NPZ_MAX_POINTS",
    "RESPONSE_TOKEN_BUDGET",
    "TOOL_NAMES",
    "B1500Admin",
    "B1500Service",
    "approx_tokens",
    "args_digest",
]
