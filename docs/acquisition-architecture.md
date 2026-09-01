# Acquisition architecture and focused-test map

This is the short working map for changes that can affect how an issue moves
from Wanted to the canonical library. It describes this fork, not upstream.
Use live state for diagnosis; this document describes ownership and invariants,
not the current queue contents.

For a compact read-only runtime snapshot, run:

```bash
python3 utilities/mylar_state.py --compact
```

## Primary acquisition flow

```text
issues / annuals: Wanted
        |
        v
enqueue_search -> background_jobs reservation -> SEARCH_QUEUE
        |
        +-- local candidate file -------------------------+
        +-- exact retained-pack member -------------------+--> PP_QUEUE
        |                                                  |
        `-- provider discovery -> accepted route           |
                               -> issue: Snatched           |
                               -> ddl_info + DDL/JD2 queue  |
                                      |                    |
                         downloaded and extracted ----------+
                                                           v
                                      PostProcessor -> content validation
                                                           |
                                      +-- reject: no publish; retry or Failed
                                      `-- accept: file operation -> Downloaded
                                                   + Post-Processed history
```

Stage ownership:

1. [`mylar/queues/search.py`](../mylar/queues/search.py) owns durable search
   reservation, dispatch, retry deferral, and the handoff to provider, cached
   pack, local-file, or post-processing work.
2. [`mylar/search.py`](../mylar/search.py),
   [`mylar/search_filer.py`](../mylar/search_filer.py), and
   [`mylar/getcomics.py`](../mylar/getcomics.py) discover and rank candidates.
   Discovery is evidence, never permission to publish.
3. [`mylar/queues/ddl.py`](../mylar/queues/ddl.py),
   [`mylar/queues/jd2.py`](../mylar/queues/jd2.py), and
   [`mylar/downloaders/`](../mylar/downloaders/) own transfer progress, mirror
   rotation, extraction, and the handoff to `PP_QUEUE`.
4. [`mylar/PostProcessor.py`](../mylar/PostProcessor.py) owns final identity
   matching, calls [`download_validation.py`](../mylar/download_validation.py),
   performs the verified file operation, and only then publishes the library
   state.
5. [`mylar/queue_recovery.py`](../mylar/queue_recovery.py) may repair stale work
   only after proving that no active DDL row, durable job, or pack owns it.

Normal failure behavior depends on the boundary:

- A provider miss leaves the issue Wanted and closes the durable search job.
- A single-issue provider section explicitly labelled as an annual or special
  cannot cross into a regular tracked issue merely because its number matches;
  mixed bounded packs retain their independently validated regular members.
- A transient search or transfer is deferred without surrendering ownership.
- Exhausted DDL mirrors persist the failed route, reverse affected pack state,
  and return eligible work to search.
- A final content rejection is recorded before publication. A rejected DDL
  route returns the issue to Wanted and queues a different candidate when one
  can be tried.
- `ddl_info.status='Completed'` means transfer/extraction completed. It does not
  prove that the issue is Downloaded; post-processing validation is the gate.

## Quality-upgrade flow

The canonical issue does not become Snatched while a replacement is evaluated;
its existing library copy remains present.

```text
library_quality: available
        |
        v
prepared -> searching -> snatched -> validating -> completed
    |          |            |            |
    +----------+------------+------------+--> terminal non-install state
```

[`mylar/quality_attempts.py`](../mylar/quality_attempts.py) is the authoritative
attempt state machine. Active states are `prepared`, `searching`, `snatched`,
and `validating`. Terminal states include accepted completion, rejection,
rollback, deferral, provider exhaustion, unsupported live paths, and download
failure.

Upgrade invariants:

- Create and checksum a rollback backup before queueing the replacement.
- Do not change the issue from Downloaded merely because a replacement was
  found or downloaded.
- Require the exact ComicVine IssueID, a readable archive, safe page coverage,
  and a measurable quality gain before publication.
- Reject and clean the candidate before it can overwrite the canonical file.
- Record the installed archive again after the final file operation.
- Every issue fanned out from a pack owns its own attempt, backup, validation,
  and terminal result.
- Three recent failures of the same persisted candidate-route identity extend
  that route's retry boundary to seven times the configured interval (at least
  seven days), while a newly proven live native route remains recoverable.

[`mylar/quality.py`](../mylar/quality.py) owns upgrade selection, retained-pack
identity, exact-member fan-out, backup lifecycle, and candidate comparison.
`PostProcessor` remains the final publication boundary for both ordinary and
upgrade acquisitions.

## Durable records and identities

| Record | Meaning |
| --- | --- |
| `issues`, `annuals` | Canonical primary status and library location. |
| `background_jobs`, `job_events` | Durable lease, ownership, retry, and terminal job history. |
| `provider_catalog*` | Local discovery index and refresh coverage. |
| `provider_outcomes` | Provider result and retry boundary per issue/release/source. |
| `acquisition_decisions` | Bounded explanation of candidate decisions. |
| `ddl_info` | Transfer route and download/extraction state. |
| `snatched`, `nzblog` | Acquisition and post-processing history/lookup. |
| `acquisition_validation` | Latest fail-closed content-validation result. |
| `library_quality` | Measured canonical and alternate archive inventory. |
| `quality_upgrade_attempts` | Guarded replacement state machine and rollback path. |
| `quality_candidate_paths` | Independent advertised/download route outcomes. |
| `quality_pack_cache`, `quality_pack_sources` | Immutable pack content and provider binding. |
| `schema_migrations` | Ordered checksum of applied fork-owned schema changes. |

[`ReleaseIdentity`](../mylar/release_identity.py) and the immutable types in
[`acquisition_models.py`](../mylar/acquisition_models.py) carry stable identities
between stages. Legacy parsers still exist; extend the typed boundary
incrementally instead of introducing another independent cross-stage identity.

## Safety invariants

- In-memory queues dispatch work; SQLite is the durable source of ownership.
- Never infer queue emptiness from Wanted rows or queue objects alone. Include
  Snatched issues, active DDL, active durable jobs, and active quality attempts.
- The Health snapshot and active-work table must expose quality attempts in
  `prepared`, `searching`, `snatched`, or `validating` separately from ordinary
  durable jobs and DDL rows.
- Never publish based only on provider title, filename, archive size, or a
  successful download.
- Never mark every advertised pack sibling Downloaded. Match and validate each
  extracted member independently.
- Preserve or salvage unrepresented pack content before deleting an extraction;
  never treat the shared DDL root as disposable.
- A quality rejection must leave the original library archive unchanged.
- State changes must be guarded by the expected current state so late workers
  cannot overwrite Downloaded, Archived, or another owner's active work.
- New fork-owned schema changes are appended migrations. Never edit an applied
  migration.

## Focused-test routing

Use this prefix for every row below:

```bash
PYTHONPATH=lib .venv/bin/python -m pytest -q
```

Run the union of tests for every touched area. Add
`tests/test_acquisition_e2e.py` whenever a payload, status, or file crosses two
or more acquisition stages.

| Change area | Primary modules | Focused tests |
| --- | --- | --- |
| Release identity, issue numbers, filenames | `release_identity.py`, `acquisition_models.py`, `filechecker.py`, acquisition paths in `helpers.py`, `search_filer.py` | `tests/test_release_identity.py tests/test_filechecker.py tests/test_search_filer.py tests/test_quality_architecture.py` |
| Search queue, leases, retries, batch ordering | `queues/search.py`, `search.py`, `job_manager.py`, `workflow_jobs.py` | `tests/test_search_queue_ownership.py tests/test_search_queue_retry.py tests/test_job_manager.py tests/test_search_pack_flag.py tests/test_acquisition_e2e.py` |
| Provider catalog, cooldowns, decision traces | `provider_catalog.py`, `provider_outcomes.py`, `acquisition_trace.py` | `tests/test_provider_catalog.py tests/test_provider_outcomes.py tests/test_acquisition_trace.py tests/test_search_provider_outcomes.py` |
| GetComics discovery, releases, packs, route ranking | `getcomics.py`, `search_filer.py`, `rsscheck.py` | `tests/test_getcomics_pack.py tests/test_collected_ddl_pack.py tests/test_rsscheck_ddl.py tests/test_search_getcomics_rss.py` |
| DDL queue, mirror rotation, remote ZIP, extraction | `queues/ddl.py`, `provider_transport.py`, `downloaders/*` | `tests/test_ddl_worker_pool.py tests/test_ddl_queue_exhaustion.py tests/test_ddl_queue_priority.py tests/test_provider_transport.py tests/test_acquisition_e2e.py` |
| One download host | Matching module in `downloaders/` or `queues/jd2.py` | Matching `tests/test_mediafire.py`, `tests/test_mega.py`, `tests/test_pixeldrain.py`, `tests/test_terabox.py`, or `tests/test_jdownloader2.py`, plus `tests/test_ddl_worker_pool.py` |
| Post-processing, validation, publication | `PostProcessor.py`, `queues/postprocess.py`, `download_validation.py`, `updater.py` | `tests/test_acquisition_e2e.py tests/test_download_validation.py tests/test_postprocessor_pack_cleanup.py tests/test_postprocessor_nested_pack.py tests/test_postprocessor_annuals.py tests/test_verified_file_ops.py tests/test_updater_rescan_guards.py` |
| Quality upgrades and retained packs | `quality.py`, `quality_attempts.py`, `quality_discovery.py`, `acquisition_models.py` | `tests/test_quality.py tests/test_quality_architecture.py tests/test_acquisition_e2e.py tests/test_postprocessor_pack_cleanup.py` |
| Startup recovery and self-healing | `queue_recovery.py`, recovery paths in `queues/ddl.py`, `__init__.py` | `tests/test_acquisition_self_heal.py tests/test_ddl_worker_pool.py tests/test_search_queue_ownership.py tests/test_queue_state_transition.py` |
| Schema and database maintenance | `schema_migrations.py`, schema paths in `__init__.py`, `db_maintenance.py`, `maintenance.py` | `tests/test_schema_migrations.py tests/test_database_maintenance.py tests/test_quality_architecture.py` |
| Health, operations, and notifications | `operations.py`, acquisition routes in `webserve.py`, `notifiers.py` | `tests/test_operations_performance.py tests/test_operational_notifications.py tests/test_search_web.py tests/test_frontend_runtime_optimizations.py` |

After focused iteration, follow [`AGENTS.md`](../AGENTS.md): run the complete
suite once for the coherent batch, update behavior documentation when needed,
commit once, push once, and validate the live service separately when runtime
behavior changed.
