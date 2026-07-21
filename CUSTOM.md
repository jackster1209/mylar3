# Personal Mylar build

This branch carries the changes used by the `feedthejim` Mylar deployment.
It is intentionally maintained for personal use and is not an upstream release
branch.

## Current safety changes

- Automatic GetComics issue packs are disabled by default and controlled by
  `DDL.allow_packs` in `config.ini` or the DDL settings page.
- When packs are enabled, predictable URLs and every issue-number query are
  exhausted before the broad same-series collection fallback runs. Panini-
  branded collected editions are always rejected for this deployment.
- Manual searches can still inspect pack results while automatic packs are off.
- Pack titles with an explicit volume must match the watched series volume.
- Pack year ranges must overlap the publication dates of the watched issues that
  the pack claims to contain.
- The final GetComics download label must prove its issue range. A narrower
  archive is reconciled before statuses change; ambiguous or out-of-range packs
  are rejected.
- Pages containing several bounded archives select only the unique subrange
  containing the requested whole-number issue. This covers the live Justice
  League and Black Hammer gaps while decimal issues and overlapping ranges
  remain fail-closed.
- GetComics titles normalize Unicode dashes and safely parse issue ranges such
  as `#0–37 + Annual`, `000-040+`, and `Vol. 1 #1–16`. Malformed results are
  skipped individually instead of aborting the entire search, and literal
  parenthesized provider labels cannot be interpreted as regular expressions.
- GetComics API results with a missing or nonstandard size remain eligible for
  title, issue, volume, and year validation; they simply bypass optional size
  limits instead of being mistaken for feedparser objects and discarded. The
  provider's `0M` unknown-size sentinel follows the same path.
- Plain configured ignore terms use word boundaries, so a filter such as
  `ebook` still rejects ebook releases without falsely rejecting legitimate
  titles such as `Guidebook`; extension-like filters remain literal.
- Publisher-facing alternate issue numbers are honored during both search and
  post-processing, while Mylar keeps its canonical issue number in the library.
- Successfully processed DDL packs remove their scoped extraction directory
  after every member is accounted for, including duplicate library files.
- Numbered-issue searches cap only the final title-only fallback at five pages;
  issue/year and collected-edition queries keep their full search coverage.
- GetComics searches retain several verified release candidates. If every host
  on one release page is exhausted, later searches rank another exact matching
  release first while keeping the exhausted page as a last-resort retry.
- GetComics release labels and downloader dispatch share one canonical host
  map, including Main, Mirror, Mega, MediaFire, and PixelDrain.
- Release-page HTML is fetched once and reused from the correct cache path.
  Transient GetComics throttling defers the affected issue for a bounded retry
  without blocking the search worker or turning the source outage into a false
  not-found result.
- Pack-enabled Wanted scans seed the oldest gap in each series, prefer an exact
  provider-indexed range before probing one issue at a time, and automatically
  advance after each successful post-process. A terminal provider miss or an
  exhausted set of mirrors advances to the next Wanted issue for that pass,
  while one active search, download, or post-process per series prevents
  duplicate packs and unbounded queue growth.
- Mega shared-IP concurrency errors retry only the affected Mega item. They do
  not impose a process-wide cooldown on healthy Main, MediaFire, or PixelDrain
  downloads, and the persisted row remains recoverable after a restart.
- MediaFire files use four independently verified byte ranges when the CDN
  advertises range support, then enforce the advertised final size. Unsupported
  or failed range requests fall back to the single-stream downloader. Public
  MediaFire folders are enumerated through the official folder API, including
  pagination and nested folders; each advertised file size is verified before
  the bounded directory enters post-processing.
- Post-processing skips ComicTagger's redundant archive-conversion probe for
  files already in CBZ format and caches the stable ComicTagger version check.
  Metadata writing and final physical archive verification remain unchanged.
- When Mega rejects this server with its shared-IP concurrency limit, Mylar can
  ask the private WUT agent endpoint for a Premiumize-resolved copy. The agent
  token is read from a mounted secret, the Premiumize key stays in WUT, and the
  fallback accepts exactly one bounded comic file over HTTPS. It verifies the
  advertised size before normal archive and issue-name validation continues.
- Resolver-stage host failures such as DNS, TLS, redirect, and initial read
  timeouts are converted into ordinary mirror failures. They rotate to the
  next available host instead of terminating a long-lived DDL worker.
- A newly queued multi-issue pack jumps ahead of ordinary single-issue DDL work
  once. Any retry for that same pack returns to normal FIFO order so a broken
  collection cannot starve the rest of the queue.
- FCBD specials fall back to the matching yearly GetComics collection only
  after exact issue searches are exhausted. Mylar selects an individually
  linked book when available or a uniquely indexed archive section on newer
  pages. Predictable canonical collection URLs replace an unreliable broad
  WordPress collection query, and FCBD searches skip redundant ComicVine-title
  forms before that fallback. Multi-title archives persist the proven
  contained-book label across restarts and receive the same one-time queue
  priority as a multi-issue pack. They isolate and validate exactly one
  matching comic, and discard the unrelated extracted files before
  post-processing. Failed collection mirror types stay excluded during retry,
  so a dead final host exhausts cleanly instead of being requeued in a tight
  loop; ambiguous or unlisted collection sections remain fail-closed.
  Collection candidates retain the provider page's actual
  publication date so Mylar does not reject older specials using a fabricated
  January date.
- Exhausted exact issues can fall back to the dated GetComics weekly page.
  The page must list the exact title and issue under one publisher section;
  Mylar prefers PixelDrain's byte-range ZIP support to prove and fetch only
  the uniquely matching comic by member size and CRC. Provider filenames may
  normalize zero-padded issue numbers or omit one nonnumeric connective word
  only when one unique best member remains. If remote indexing is unavailable,
  the bounded full-pack extractor remains as a validated fallback and removes
  every unrelated file.
- PixelDrain collection-list links are resolved as lists rather than mistaken
  for file IDs. Mylar selects one uniquely named, downloadable, bounded comic,
  rejects captcha-gated entries, and post-processes the exact file directly.
  A complete validated cache file is reused after a worker restart or retry.
- Provider-maintained universe indexes can act as a final fallback after exact
  issue and normal pack searches. The resolver only exposes an individually
  bounded sub-archive whose normalized series name matches exactly and whose
  advertised issue range contains the request; unsupported mirrors, adjacent
  similarly named series, whole-index downloads, and Panini editions remain
  fail-closed.
- A provider aggregate ZIP can be used without downloading the aggregate when
  its server supports HTTP byte ranges. This last-resort resolver inspects only
  an explicitly scoped provider archive, requires one exact series/year/issue
  member below a bounded size, persists its path, byte size, and CRC across
  restarts, and streams only that member. Changed, ambiguous, collected-edition,
  or non-comic members fail closed; unrelated archive contents never enter the
  download cache or post-processing queue.
- One-shots retain their issue number for predictable URL probes, try both
  current year-suffixed and legacy no-year release URLs, and allow a narrowly
  validated publisher-title alias when only a common branding adjective
  differs. Those one-shots also probe the deterministic URL slug with that
  single adjective omitted. Legacy URLs may omit the preposition `on`, but the returned
  page still has to pass canonical title, issue, and year verification. The
  canonical `#0`/`#1` also remains available to final result
  verification even while Mylar uses its historical unnumbered one-shot query,
  so exact FCBD collection members are not discovered and then rejected.
- The custom image is published only after the complete regression suite passes.

## Image

GitHub Actions builds the `custom` branch as an ARM64 LSIO-compatible image for
the current Mac deployment:

```text
ghcr.io/feedthejim/mylar3:custom
```

The deployment keeps the standard `/config`, `/downloads`, and `/comics`
mounts. Pin a tested image digest in Compose when promoting a new build.

For an immediate local build that uses the same pinned LSIO base image:

```bash
docker build -f Dockerfile.local -t mylar3-custom:local .
```

## Verification

GetComics regression cases are prioritized from issues currently marked Wanted
or Missing in the deployed Mylar database. Keep representative coverage for
high-impact series plus volume collisions, punctuation, decimal issues, issue
zero, named issues, and TPB/HC/GN book types; do not copy the database into the
repository.

Run the focused regression suite with:

```bash
.venv/bin/python -m pytest -q tests/test_getcomics_pack.py tests/test_search_filer.py
```
