# References

Source material for developers and for the agent's knowledge files; nothing here is auto-loaded by a harness.

`manuals/`: `catalog.yaml` (the 16 indexed Keysight PDFs; the PDFs live outside the repository), `synonyms.yaml`, the
committed page corpus `corpus/` (built by `b1500 manual build`), index files and `structured/` (command, parameter,
error-code, initial-setting, WGFMU and EasyEXPERT extracts with PDF page references). Used by
`b1500 manual search|page|toc`, the citation lint, driver and simulator code and the knowledge files. Indexes and
`structured/` are never modified (`docs/manuals.md`).

Elsewhere: domain knowledge in `.agents/skills/b1500-test/knowledge/`, debug runbooks and cases in
`.agents/skills/b1500-debug/`, recipes in `recipes/`, runtime configuration examples in `config/` (live copies in the
gitignored `config/local/`). Never commit credentials, unreleased sample identifiers or unsafe station details.
