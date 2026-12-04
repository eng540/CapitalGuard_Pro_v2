# Branch governance (audit P3, 2026-12-04)

Facts (counted from `git branch -r`): see the numbers in the audit report. Most remote branches are `eng540-patch-N` GitHub web-editor branches.

## Rules
1. `develop` is the deploy branch (the bot auto-deploys from it; the ai-service auto-deploy is off on purpose). Nothing reaches `develop` except a fast-forward from a branch whose CI run on that exact SHA is green.
2. No force-push, no history rewrite, no Railway Rollback.
3. Work branches are named `fix/<topic>-<date>`, `feat/<topic>-<date>` or `docs/<topic>-<date>`. Web-editor branches (`eng540-patch-*`) are not used for new work.
4. A production migration is additive (new table or nullable column) with a working downgrade, or it needs the owner's explicit yes. Back up first when a backup can be made; when none can (no paid plan), the owner's decision is recorded in the change log.
5. Every change log entry states what is code-proven, test-proven, live-proven and unproven.
6. Old `eng540-patch-*` and finished work branches are not deleted without the owner's yes; they stay as history.
7. Workflow files (`.github/workflows`) change only with a token that has the `workflow` scope.

## Open items
- Branch protection (required CI, no force-push) needs the repository admin; not set by this audit.
- The PG-only tests do not run in CI yet (patch prepared, see the audit report).
