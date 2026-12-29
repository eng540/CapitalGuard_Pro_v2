# CI / local-resource rules — 2026-12-29

Proven causes (audit 2026-12-28, `resource-cycles-ci-storage-2026-12-28.md`):
superseded-head CI kept running against the standing rule; Core CI hung
>60 minutes three times (#8312/#8313/#8315); /tmp (512MB tmpfs) filled to
100% three times with pytest leftovers; local records grew to ~3.4GB with
no index. Watermark, execution-queue limit, zombie closure and the
53-tree deletion were already done and are not repeated here.

## Rules now in force

1. **Superseded runs cancel immediately.** Every push/PR workflow
   (`ci.yml`, `atomic-generated-backup-restore.yml`,
   `synthetic-encrypted-pg-recovery.yml`) declares a concurrency group
   per workflow+event+ref with `cancel-in-progress: true`. A newer head on
   the same branch/PR cancels the older run at once; the event name in the
   key keeps the weekly schedule (default-branch ref) from cancelling, or
   being cancelled by, a push to main. Manual dispatch gets a per-run
   group so a deliberate rerun neither cancels nor is cancelled.
   Acceptance: zero superseded checks running.
2. **Declared job bounds name the hang.** Core job 25m (was 60m), its
   test step 20m with `faulthandler_timeout=300` (stack dump of the
   hanging test after 5m) and `--durations=20`; the step cap sits below
   the job cap so failure annotation and the junit artifact always run.
   Frontend job 20m (was unbounded). PostgreSQL steps already carried
   per-step caps and faulthandler dumps; unchanged.
   Acceptance: any hang is named in minutes, never an hour.
3. **Local full suite only through the bounded runner.**
   `scripts/run_pytest_bounded.sh` puts `--basetemp` inside /tmp under a
   short unique name, removes it on exit whatever the result, prints
   /tmp usage before/after, and refuses to start above 60% /tmp.
   Layering stands: affected + PostgreSQL locally before push, the full
   suite in CI on the final head only; a local full run only for a named
   wide-regression suspicion.
   Acceptance: /tmp never exceeds 60% from test leftovers.
4. **Records are indexed and archive-ready, never silently deleted.**
   `scripts/records_index_archive.py both <records-dir>` writes
   `INDEX.md` (measured sizes, largest entries) and packs top-level
   `.md` records older than 7 days into `archive/records-YYYY-MM.tar.gz`
   with a SHA-256 manifest, verified by listing back. Reruns merge into the
   existing monthly archive (atomic rename), so a record archived earlier
   survives a rerun after its source is deleted. Originals stay;
   deleting records remains an owner decision, unapproved.
   Acceptance: monthly record growth is measured in the index.

## Not done here, named

- Schedule/cadence changes (execution/report/proof frequency, mtnfas):
  owner decision, not touched.
- Deleting records, venvs or definitions: owner decision, not touched.
- A per-test hard timeout plugin (pytest-timeout) would need a new
  dependency in requirements.txt; faulthandler + step cap covers naming
  the hang without one.
