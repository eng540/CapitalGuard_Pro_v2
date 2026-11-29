# Package map (updated by the doc 19 review)
- NN-*.md: audit documents 00-19 (19 = final audit review; 18 = final synthesis).
- evidence/central_findings_registry.csv: THE source for finding id, severity, verification class, repro, implementation tier, chain and owner decision (84 rows: 82 distinct items plus retired F-53 and merged F-55). Regenerate with evidence/build_registry.py.
- evidence/module_coverage_levels.csv: per-module coverage level for all 181 src .py files (Initial Read needs cited line ranges or a documented read; mention-only is Inventory Only), from evidence/coverage_ledger.py (needs a coverage JSON from the repro runs; see doc 19 section 7). module_census_ledger.csv is the LOC/importer census only (the identical module-census.csv was removed).
- repro/: reproduction scripts. run_all.py runs 45 of them with pass/fail expectations (Python 3.11+, requirements.txt, pytest). run_f41_on_disposable_pg.py covers F-16/F-41 (needs pgserver). pg_disposable_migrate.py covers F-06 and is expected to fail without pg_trgm. All data is synthetic, no network, no production.
- evidence/: xpath results, UI screenshots (ui-screenshots/, "fixture-" files use synthetic fake data), repro_auth_date.py, repro_signal.py (router only; superseded by repro/repro_f15_real_app.py).
Scope: bounded audit of commit e4d89185; not a complete takeover.
