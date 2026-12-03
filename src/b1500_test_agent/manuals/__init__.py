"""Local manual corpus: the Keysight manuals as searchable page text, without the PDFs.

- ``catalog`` – ``references/manuals/catalog.yaml`` and ``synonyms.yaml``, the manuals folder and PDF location.
- ``build`` – ``b1500 manual build [--check]``: PDF pages → the committed ``references/manuals/corpus/``.
- ``search`` – the read-only queries ``search`` (BM25), ``page``, ``toc`` and ``status`` over that corpus.

Imports only ``models`` and ``fsio``; used by the CLI, ``b1500 doctor`` and the citation lint. Nothing here
talks to an instrument.
"""

from b1500_test_agent.manuals.catalog import ENV_MANUALS_DIR, ManualError, ManualPaths, load_catalog

__all__ = ["ENV_MANUALS_DIR", "ManualError", "ManualPaths", "load_catalog"]
