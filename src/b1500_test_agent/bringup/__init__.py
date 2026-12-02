"""Lab bring-up helpers behind the CLI-only ``b1500 bringup`` group (blueprint v2 2.1, 7; v2.1 plan §4.1).

- ``station`` – ``propose_station`` (``propose-station``) and ``bringup_status`` (``status``);
- ``records`` – ``capture`` (anonymized golden fixtures) and ``record`` (draft validation records);
- ``steps`` – the verbs ``next``, ``done`` and ``check`` of the step sequence;
- ``verify`` – one verifier per verify kind and the re-verification of ``check``;
- ``ledger`` – stage-file readers, ``steps.yaml``, the hash-chained step ledger and the session/order logic.

The package imports only ``service``, ``models`` and ``fsio``; inside it each module imports only the ones after it in
the chain ``station → records → steps → verify → ledger`` (``ledger``: only ``models`` and ``fsio``; layering test).
This file imports nothing: callers import the module they use.
"""
