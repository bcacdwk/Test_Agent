"""Recipe registry, planner, executor and measurement kinds (blueprint 2.6).

``registry.RecipeRegistry`` loads ``recipes/`` against the kinds (``kinds.default_kinds``); ``planner.Planner`` turns a
``PlanRequest`` into a rule-checked, hash-identified ``PlanRecord`` stored by ``planner.PlanStore``;
``executor.Executor`` is the API the service wraps: ``plan``, ``revalidate``, ``load_plan`` and ``run`` (never raises
to adapters). This package module imports nothing: importers name the module (``catalog.schema``, ``catalog.planner``
...), so importing one kind or the schema does not load the executor, the registry and every kind.
"""
