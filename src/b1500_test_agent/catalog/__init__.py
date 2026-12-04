"""Recipe registry, planner, executor and measurement kinds.

``registry.RecipeRegistry`` loads ``recipes/`` against the kinds; ``planner.Planner`` turns a ``PlanRequest`` into a
rule-checked, hash-identified ``PlanRecord`` (``planner.PlanStore``); ``executor.Executor`` is the API the service
wraps (``plan``, ``revalidate``, ``run``). This package module imports nothing, so importing one kind or the schema
does not load the executor, the registry and every kind.
"""
