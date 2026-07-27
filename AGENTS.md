# Repository Instructions

This repository is `feedthejim/mylar3`, a personal, AI-maintained Mylar3 fork
used by the repository owner. Changes should optimize for this fork's live
deployment and workflows while preserving a clear path back to upstream where
practical.

## Required Completion Workflow

For every task that changes this repository:

1. Preserve unrelated work already present in the working tree. Commit only the
   task's changes unless the user explicitly asks to include everything.
2. Run focused checks appropriate to the change and report any remaining test
   boundary honestly.
3. Update `CUSTOM.md` whenever a change adds, removes, or materially alters
   behavior that differs from upstream Mylar3.
4. Commit all completed, in-scope changes before declaring the task finished.
5. Push the commit to this fork's `origin` on the active branch (normally
   `custom`).
6. Verify that the local commit matches the remote branch and that no in-scope
   changes remain uncommitted.

Do not push directly to `MylarComics/mylar3` or open an upstream pull request
unless the user explicitly requests it. Never commit credentials, tokens,
runtime configuration, private library content, caches, databases, or backups.
If a commit or push is blocked, explain the blocker instead of describing the
work as complete.

Live deployment and Git publication are separate completion checks: when a task
changes the running Mylar service, validate the live service as well as
committing and pushing the source.
