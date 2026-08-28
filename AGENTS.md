# Repository Instructions

This repository is `feedthejim/mylar3`, a personal, AI-maintained Mylar3 fork
used by the repository owner. Changes should optimize for this fork's live
deployment and workflows while preserving a clear path back to upstream where
practical.

## Operating Defaults

A short, outcome-focused prompt is sufficient. Do not require the owner to
repeat repository paths, deployment details, or this workflow.

- For `investigate`, `audit`, `explain`, or a question, inspect read-only state
  and report evidence without changing code or live services.
- For `fix`, `change`, `build`, or a short approval such as `do it`, complete
  the previously reviewed in-scope work, validate it, publish it, and verify
  live behavior when the running service is affected.
- For `monitor ... until ...`, keep checking and safely repairing in-scope
  failures until the stated terminal condition is verified or a genuine
  blocker requires owner input.
- For queue work, report primary Wanted/Snatched issues, active DDL work,
  active background jobs, and quality-upgrade work separately. Historical
  failures and inactive quality candidates do not make an active queue nonempty.

## Burst Development

Development is sporadic and should optimize for a clean, resumable burst:

1. At the start, confirm the branch, remote SHA, pre-existing worktree changes,
   deployed revision, and relevant live state.
2. Iterate locally with the narrowest useful tests. Do not publish each exposed
   symptom as a separate intermediate commit.
3. Once the coherent batch is stable, run the complete regression suite once,
   update fork documentation, commit once, and push once.
4. Treat compatibility matrices as scheduled or explicitly requested safety
   checks, not as a release gate for the ARM64 personal deployment. Keep local
   image builds bounded; the tested ARM64 CI artifact is authoritative.
5. End with a concise handoff and preserve unrelated pre-existing files.

## Acquisition Change Routing

Before changing queue, provider, downloader, post-processing, quality-upgrade,
or acquisition-schema behavior, read
[`docs/acquisition-architecture.md`](docs/acquisition-architecture.md). Use its
module-to-test table for focused iteration. Update the map in the same coherent
batch whenever stage ownership, durable state, safety invariants, or focused
test routing changes.

## Required Completion Workflow

For every coherent batch that changes this repository:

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
