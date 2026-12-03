"""The operator path: what a lab user runs to install, check and update the station's software.

``update`` (``b1500 update``), ``doctor`` (``b1500 doctor``), ``harness`` (``b1500 harness init``) and the checks they
call: ``harness_versions`` (the harness profile table, validated and installed harness versions), ``mcp_smoke`` (the
MCP server as a harness config starts it), ``budget`` (the tool surface's token count), ``sync_harness`` (the
``.claude/skills/`` copy) and ``trust`` (whether each harness trusts the clone). Never imports ``devtools`` or
``adapters`` (layering test), so a change to the maintainer tooling cannot break these commands; ``devtools`` may
import this package.
"""
