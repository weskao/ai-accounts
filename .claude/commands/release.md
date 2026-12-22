---
description: Release ai-accounts — merge develop into main, publish the release, merge main back into develop.
argument-hint: "[version] [-y|--yes]   e.g. /release 1.2.3 -y (or --yes)"
model: sonnet
---

# Release (ai-accounts)

Read `$HOME/.claude/commands/release.md` and follow it in full with the same arguments. Only the
steps below differ; where they conflict, this file wins.

## 1. Merge develop into main (replaces the Phase 0 question)

Run `release-prep.sh` as in Phase 0, then do not ask which branch to release:

- `CLEAN` is not `yes` → stop and list the uncommitted files. Never stash or commit them.
- `DEVELOP_AHEAD` is empty → stop: this flow needs a `develop` branch.
- `DEVELOP_AHEAD` > 0 → run the global "Merge develop into main and release" block.
- `DEVELOP_AHEAD` is `0` → `git checkout main && git pull --ff-only origin main`, nothing to merge.

Started from a feature branch → say that its commits not yet in `develop` are left out of the
release. Never merge the feature branch into `main` directly.

Conflicts → the global **Conflict handling** (Phase D): keep both sides' intent, ask when it is
unclear, run `uv run pytest` and `uv run ruff check .` before committing the merge.

Then re-run `release-prep.sh` and continue.

## 2. Release

Phase T, Phase A and Phase B unchanged. A failed or half-finished release is fixed first; do not
start step 3 before the tag and the GitHub Release exist.

## 3. Merge main back into develop (Phase D, always)

Run Phase D even when `DEVELOP_AHEAD` was `0`, with the same conflict handling. Done only when, after
`git fetch origin`, this exits 0:

```bash
git merge-base --is-ancestor origin/main origin/develop
```

Add its result to the final report.
