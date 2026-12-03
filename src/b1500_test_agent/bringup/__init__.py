"""Lab bring-up helpers behind the CLI-only ``b1500 bringup`` group.

``station`` (``propose-station``, ``status``), ``records`` (``capture``, ``record``), ``steps`` (``next``, ``done``,
``check``), ``verify`` (one verifier per verify kind), ``ledger`` (stage files, ``steps.yaml``, the step ledger and the
session and order logic). The package imports only ``service``, ``models`` and ``fsio``; inside it each module imports
only the ones after it in the chain ``station → records → steps → verify → ledger`` (layering test). This file
imports nothing.
"""
