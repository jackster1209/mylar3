# Fork differences

This branch carries the changes used by the `feedthejim` Mylar deployment.
It is intentionally maintained for personal use and is not an upstream release
branch.

This document is the canonical register of intentional differences from the
`nightly` branch of [MylarComics/mylar3](https://github.com/MylarComics/mylar3).
It describes behavior and operational tooling rather than attempting to list
every changed file or commit. Agents must update it whenever they add, remove,
or materially change a fork-specific behavior.

Last reviewed against upstream `nightly`: **2026-08-07**

## Difference index

- [DDL acquisition, queueing, and safety](#ddl-acquisition-queueing-and-safety)
- [Notifications and operator signals](#notifications-and-operator-signals)
- [Post-processing and metadata](#post-processing-and-metadata)
- [Collection quality and upgrades](#collection-quality-and-upgrades)
- [UI, API, and pull-list behavior](#ui-api-and-pull-list-behavior)
- [Acquisition coordination and database performance](#acquisition-coordination-and-database-performance)
- [Build and deployment](#build-and-deployment)
- [Maintenance and repair tooling](#maintenance-and-repair-tooling)
- [Verification](#verification)

## DDL acquisition, queueing, and safety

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
  are rejected. An explicitly annual or special single-issue section cannot
  satisfy a regular tracked issue with the same number. Mixed bounded runs
  such as `#1 - 22 + Annual` remain eligible for their regular issue members.
- When one GetComics page contains separately labelled issues, only mirrors for
  the requested issue remain eligible; a later same-host link for a neighboring
  issue cannot overwrite it. Explicit TPB, HC, GN, omnibus, and complete-
  collection releases are never accepted for a standard watched issue merely
  because their volume number matches the issue number. The identity guard does
  admit an already-validated bounded issue pack from a collection page when
  pack acquisition is enabled; ordinary collected-edition candidates remain
  fail-closed.
- Exact-series catalog titles whose sitemap punctuation was flattened can seed
  collection discovery when they begin with an explicit numeric issue run.
  The canonical page must still prove one bounded download subrange for that
  same series, so omnibus, book, TPB, and near-title hints remain ineligible.
- Pages containing several bounded archives select only the unique subrange
  containing the requested whole-number issue. This covers the live Justice
  League and Black Hammer gaps while decimal issues and overlapping ranges
  remain fail-closed.
- GetComics titles normalize Unicode dashes and safely parse issue ranges such
  as `#0–37 + Annual`, `000-040+`, and `Vol. 1 #1–16`. Malformed results are
  skipped individually instead of aborting the entire search, and literal
  parenthesized provider labels cannot be interpreted as regular expressions.
  Short unnumbered catalog titles and titles with incomplete dash suffixes are
  bounds-checked so they cannot abort discovery of later exact issues.
- GetComics API results with a missing or nonstandard size remain eligible for
  title, issue, volume, and year validation; they simply bypass optional size
  limits instead of being mistaken for feedparser objects and discarded. The
  provider's `0M` unknown-size sentinel follows the same path.
- Plain configured ignore terms use word boundaries, so a filter such as
  `ebook` still rejects ebook releases without falsely rejecting legitimate
  titles such as `Guidebook`; extension-like filters remain literal.
- Publisher-facing alternate issue numbers are honored during both search and
  post-processing, while Mylar keeps its canonical issue number in the library.
- Explicit GetComics dual-number labels such as `#14 (#800)` can match either
  advertised issue number. This applies only to non-pack releases with both
  hash marks and parentheses; normal series, year, volume, and book-type
  validation remains mandatory, and the watched ComicVine IssueID stays the
  post-processing identity.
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
  If a persistent GetComics session is throttled, Mylar retries the public page
  or native direct-download redirect once through a fresh connection before
  deferring the affected issue for a bounded retry. This avoids cookie- or
  connection-specific 429 loops without blocking the worker or turning a
  source outage into a false not-found result. A recovered direct response is
  streamed immediately instead of being discarded for a second range request.
- Provider HTTP starts share one host-scoped coordinator across discovery,
  release-page inspection, redirects, and native downloads. Repeated HTTP 429s
  open a bounded circuit breaker only for that hostname, increase request
  spacing adaptively, and preserve the provider's `Retry-After` boundary.
  Healthy mirror hosts continue immediately, while one stale session receives
  exactly one clean-session retry before the host cooldown is applied.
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
  the bounded directory enters post-processing. Explicit `Cover ONLY` extras
  are skipped so an unavailable supplemental image cannot fail a comic pack.
- Rediscovered releases reuse an existing queued/downloading row instead of
  relabeling or enqueueing the active download. Annual searches accept a pack
  only when an exact annual member is verified; a regular-series full-pack
  fallback cannot apply regular IssueIDs to the annual table.
- Pack ownership is limited to issues already in an active acquisition state
  (`Wanted`, `Snatched`, or `Failed`); a broad archive cannot silently expand
  the requested batch by converting intentionally `Skipped` issues. Anchored
  pack post-processing enforces the same gate before publishing each member;
  explicit quality-upgrade packs remain exempt.
- Pack year validation uses the requested issue's own publication date rather
  than any issue in an overlapping-number series, preventing an archive ending
  in 2003 from matching a different Wolverine volume that began in 2003.
  When a sitemap title omits years, two distinct completed exact members bind
  that release page to its proven watched ComicID; explicit multi-volume pages
  and pages with mixed ownership evidence remain unrestricted.
  Expected non-overlapping search candidates are logged as informational
  filtering rather than runtime warnings. Required GetComics request-throttle
  waits are likewise informational because they indicate healthy rate limiting,
  not provider failure. Provider search results log only a compact debug-level
  candidate count instead of serializing the full result catalog at INFO.
- PixelDrain files likewise use four bounded, verified byte ranges by default
  and preserve both valid sequential prefixes and partial range files across
  restart. Range state uses the stable queue ID, so changing the issue that
  triggered a pack does not discard transferred bytes. If concurrent ranges
  are rejected, the downloader resumes the sequential prefix with one stream.
  Concurrency is configurable from one through eight with
  `MYLAR_PIXELDRAIN_SEGMENTS`.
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
- Main and Mirror dispatch always releases the legacy process-wide DDL lock,
  including when cookie or session setup raises before the downloader's own
  cleanup. Persisted work therefore cannot remain queued behind a worker that
  is alive but permanently sleeping on a stale lock.
- Acquisition self-healing compares legacy local-time snatch rows against a
  local-time boundary and treats every primary issue inside an active persisted
  pack range as durably owned. It cannot requeue healthy pack siblings merely
  because their shared DDL row belongs to the pack's trigger issue.
- Range-capable Main and Mirror downloads reconnect in bounded segments. If a
  host truncates one segment, Mylar preserves the verified prefix and retries
  from the exact next byte with a bounded attempt limit; returned
  `Content-Range` offsets must match before any resumed bytes are appended.
  Exhausted immediate reconnects become delayed host-only retries with the
  actual partial-file size, rather than terminal mirror failures or duplicate
  appended bytes.
- GetComics retry failures identify the exact download candidate rather than
  excluding every file on that host. A broken preferred HD MediaFire or
  PixelDrain link therefore cannot hide a distinct working SD mirror on the
  same release page; legacy host-wide failure values remain supported for
  older callers and pack-selection paths.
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
  download cache or post-processing queue. Because the same aggregate host can
  intermittently omit `Content-Range`, an otherwise verified member receives
  one fresh-session range retry. Missing-range responses, timeouts, and brief
  connection or routing failures then receive bounded delayed host retries;
  changed member size or CRC still fails closed immediately.
- Startup recovery also resumes a completed DDL file whose issue deliberately
  remained `Downloaded` during an active quality-upgrade attempt. It searches
  both the downloader's suffixed name and the clean post-processing name, so a
  restart between download and validation cannot strand an upgrade as
  `Snatched`.
- One-shots retain their issue number for predictable URL probes, try both
  current year-suffixed and legacy no-year release URLs, and allow a narrowly
  validated publisher-title alias when only a common branding adjective
  differs. Those one-shots also probe the deterministic URL slug with that
  single adjective omitted. Legacy URLs may omit the preposition `on`, but the returned
  page still has to pass canonical title, issue, and year verification. The
  canonical `#0`/`#1` also remains available to final result
  verification even while Mylar uses its historical unnumbered one-shot query,
  so exact FCBD collection members are not discovered and then rejected.
- Numbered annual series retain their canonical issue number instead of being
  treated as unnumbered one-shots solely because `Annual` appears in the
  title. GetComics matching accepts the narrowly bounded publisher form that
  places the exact release year immediately beside `Annual` and probes that
  predictable URL, while exact issue/year verification and collection
  rejection remain mandatory. A GetComics annual candidate must itself contain
  an explicit `Annual` marker, preventing a newer four-digit regular issue such
  as `#1112` from being reinterpreted as an unnumbered annual's publication
  year.
- The custom image is published only after the complete regression suite passes.

## Collection quality and upgrades

- The **Quality** page inventories every CBZ and CBR using representative interior-page
  dimensions, exposes the current quality distribution, and separates urgent,
  likely, and compare-if-available upgrade candidates. Archive size and
  compression density are shown as context but do not determine the tier.
  macOS `__MACOSX` and `._` resource-fork entries are excluded from page counts
  and samples even when they carry an image extension.
  Inventory ownership distinguishes tracked Downloaded files, tracked Archived
  files, StoryArc copies, primary-library alternates, and genuinely untracked
  identities. An Archived row with no saved location can be inferred from a
  unique non-StoryArc archive carrying its ComicVine IssueID, while archives
  whose identity is not tracked remain visible as identity review but cannot
  abort or enter the automatic drain. Provider discovery and every attempt-state
  update apply only to the tracked primary copy, so an upgrade search cannot
  relabel StoryArc or alternate copies as failed downloads. Upgrade attempts
  use one guarded compare-and-set state machine for prepared, searching,
  snatched, validating, and terminal outcomes; stale workers cannot overwrite
  a newer result, and every terminal transition invalidates discovery once.
- Local copies are compared with their canonical tracked archive by page
  payload identity, measured dimensions, and page count. The Quality page
  exposes exact duplicates, lower-quality copies, higher local alternatives,
  equivalent scans, and StoryArc copies separately. A fully decoded local
  upgrade with matching ComicVine identity and safe page coverage can become
  the tracked Mylar location without deleting the former canonical copy;
  higher-resolution files with a material page deficit remain explicit risky
  comparisons for manual review. Healthy untracked collected editions and
  StoryArc-only identities are identity-review items, not corrupt-file repairs.
  The guarded cleanup fully
  decodes the canonical archive, rechecks ComicVine identity and page safety, makes
  and checksum-verifies a path-preserving backup, and removes only proven exact
  or lower-quality alternates inside the configured comics root. StoryArcs and
  ambiguous/equivalent copies are never cleanup candidates.
- A durable daily monitor refreshes provider-catalog availability and performs
  a full collection rescan on the configured cadence (weekly by default).
  If verified cleanup removes a comic after the scan's initial path snapshot,
  the vanished path is skipped as absent instead of aborting the inventory.
  Compare-release candidates are included by default, and automatic upgrades
  are opt-in with a configurable concurrency limit (48 in this fork by default).
  Candidate retry cooldown is a separate setting (24 hours by default), so
  failed mirrors can be reconsidered daily without rescanning ten thousand
  local archives. Existing databases add that setting before the startup
  default row is inserted, avoiding a partial schema migration on first
  deployment.
- Every automatic upgrade checksum-verifies a private backup before search.
  Pack results are disabled unless discovery has validated the pack or a
  candidate-less deep provider search still needs to inspect legacy aggregate
  pages. The existing library file is not mistaken for a new search result,
  and the downloaded candidate must pass archive, ComicVine
  identity, bounded page-count, and measurable image-dimension checks before Mylar's
  atomic file operation can replace the current copy. Rejected candidates
  leave the original in place and restore the issue's Downloaded status.
  Multi-file packs ignore provider entries explicitly labelled cover-only and
  members of variant-cover subdirectories during an upgrade, even when cover
  filtering is disabled globally, so a variant-cover scan cannot outrank the
  real digital issue. Page-count validation discounts only filename-explicit
  cover variants and scanner-credit pages; unknown extra pages still count, so
  the collected-edition safety bound remains intact.
- Extracted multi-file quality packs remain cached while the automatic drain
  advances through other eligible issues from the same release. Cache lookup
  honors the downloader's actual `tmp_filename`, ranks complete issue manifests
  ahead of explicit extras archives, and creates a dedicated durable cache row
  before the shared downloader row can be rebound to another issue. One cache
  hit indexes the pack once and sends each sibling post-processor only its one
  unambiguous archive member, then fans out across every open upgrade slot for safely covered sibling
  IssueIDs; each sibling still gets its own checksum-verified rollback backup,
  ComicVine identity check, archive audit, page gate, and measured-resolution
  decision. Cache identity includes the extracted content manifest, so a
  replaced archive at the same provider URL does not inherit an older
  rejection. A separate content-to-source binding ties that immutable manifest
  to its canonical provider and resolved URLs, so cache reuse and protection
  survive the mutable per-issue suffix on an extraction directory. A terminal
  result cools down that exact immutable cache identity
  before refill or sibling fan-out can select it again; a newly downloaded
  full manifest on the same release page remains independently eligible. A
  failed member match no longer deletes the pack immediately and
  forces the next issue to download the same multi-gigabyte archive again;
  normal drain pruning removes it after the release has no eligible work left.
  Pruning first collapses byte-equivalent extraction directories while keeping
  one complete manifest. Remaining unique files are checksum-verified into a
  dedicated `Pack Extras` library folder before the final cache copy is
  removed; explicit extras packs follow the same preserve-before-delete rule.
- Startup post-processing recovery binds a completed DDL row to the active
  quality attempt's exact candidate page. An older completed download for the
  same IssueID can no longer race the interrupted active release, reject the
  attempt, and leave its real download orphaned. It also ignores historical
  completed rows while another row for that IssueID is queued or downloading,
  so a resumable partial ZIP is never mistaken for a completed pack and
  extracted before its downloader restarts. A recovered multi-file quality
  pack is indexed once and only its one unambiguous tracked member is sent to
  post-processing. If the member is absent, recovery closes the attempt as a
  content mismatch instead of traversing every archive in the pack.
- Bounded direct downloads write 64 KiB chunks and reject a connection that
  transfers less than 1 MiB in a 30-second progress window. This detects
  provider slow-trickle responses that keep the socket alive indefinitely
  without advancing the on-disk partial; the normal resumable mirror retry
  preserves every verified byte already written.
- The direct-download worker pool is bounded from one through four with
  `MYLAR_DDL_WORKERS`; this fork's deployment uses four so independent release
  downloads can progress together while per-host pacing and cooldowns remain
  enforced.
- Large resumable downloads from the GetComics `comicfiles.ru` CDN fetch eight
  bounded ranges concurrently by default, configurable from one through eight
  with `MYLAR_CDN_SEGMENTS`. Each range is verified in a private temporary file
  and only complete batches are appended in order, so faster transfers do not
  turn the target into a sparse or falsely complete archive after failure.
  Restart recovery retains the exact persisted partial filename after a shared
  pack row is rebound to another IssueID; if that file and byte offset do not
  agree, it safely restarts at zero instead of appending ranges past an empty
  renamed target. If the CDN limits parallel range connections, the same
  attempt falls back to one bounded sequential stream from the latest fully
  appended batch instead of retrying the rejected parallel pattern forever,
  including when the first rejected batch has not created the target yet.
- Exact-member inspection distinguishes a regular numbered event issue from a
  separately labeled `Infinite`, preview, program, or covers-only companion.
  It can therefore fetch the one bounded story archive instead of downloading
  a multi-gigabyte pack whose unrelated member may be corrupt.
- Read-only GetComics path inspection also streams the release page under an
  8 MiB size bound and a total-time limit. A server that sends tiny keepalive
  fragments can no longer hold the full-library monitor at 90 percent forever;
  the path remains temporary and is eligible for a later retry.
- A single-range legacy issue pack now retains every native mirror whose
  advertised bounds contain the requested issue. The old fallback kept only
  the first Download Now link, preventing the authorized quality-upgrade
  TeraBox override from ever seeing a live TeraBox, Mega, or other sibling.
- Active quality searches merge their issue-scoped, read-only path-probe
  results into RSS-derived download options. Failed or dead routes remain
  excluded, while a live native TeraBox or advertised native mirror can be
  selected even when the provider RSS entry exposes only Download Now.
- A verified quality replacement whose normalized filename differs from its
  baseline now removes the superseded archive only after confirming the new
  file is installed beside it and the rollback backup still matches exactly.
- A fresh native-path probe can also rearm legacy `available` terminal
  outcomes, allowing releases discovered before the current path-state model
  to use newly verified exact-member or TeraBox routes without waiting a day.
- Replacement validation rejects archives explicitly labeled `upscaled` or
  `AI-####p` unless the library's **Allow verified AI-upscaled replacements**
  setting is enabled. The opt-in is captured on each attempt, while ComicVine
  identity, archive integrity, page count, and measured-resolution gates stay
  mandatory.
- The TeraBox downloader accepts already-probed direct HTTPS share URLs on its
  strict official-host allowlist as well as GetComics redirect wrappers. This
  lets issue-scoped path probes hand a verified native route to acquisition.
- Pack acquisition now checks the actual download section year against the
  watched issue dates, and probed mirrors inherit that section year. Legacy
  pages with ambiguous titles can no longer queue an explicit wrong-volume
  pack such as a 2013 section for a 2012 issue.
- Catalog discovery accepts an advertised pack volume when tracked metadata
  omits `ComicVersion`, while still rejecting explicit version mismatches and
  requiring the normal series, issue-range, and publication-year checks.
- Implausibly expanded archives are treated as collected editions, rolled-back
  releases enter the normal retry cooldown, and StoryArc duplicates never
  become independent automatic-upgrade work.
- Successful replacements are re-audited in their final location. The Quality
  page keeps the candidate, attempt, rejection reason, backup, and completion
  history visible; expired upgrade backups are pruned on the configured
  retention period measured from rollback-copy creation, not the original
  comic's older filesystem timestamp.
- GetComics upgrade searches persist every advertised variant and size for the
  Quality comparison view. When a page offers HD-Digital, mirror retries remain
  restricted to that source release and never fall through to SD-Digital.
  HD-Upscaled is considered after HD-Digital only when the explicit library
  setting is enabled. Unlabelled releases can still pass the measured final gate.
- Initial Wanted acquisitions apply the same quality-first ordering after
  issue, volume, year, and pack-range validation: HD-Digital, HD-Upscaled,
  SD-Digital, then unlabelled. The configured GetComics host order breaks ties
  only between mirrors of the best available release, avoiding a lower-quality
  first download followed immediately by a separate upgrade.
- Every advertised GetComics mirror is also persisted as an independent path,
  including its exact wrapper URL, host, variant, advertised size, native
  downloader support, availability observation, and last download outcome.
  Native failures, temporary throttling, dead links, reachable TeraBox landing
  pages, and other externally handled paths therefore remain distinct instead
  of collapsing into a single `not_available` result. A provider search cannot
  close an upgrade as unavailable while a native, temporary, or advertised
  external route remains, and vanished page links are retired on recheck.
  Merely visible native buttons remain `advertised` until an actual selection
  or download proves them; they are not presented as verified availability.
  Candidate and route handoff uses immutable typed values backed by the shared
  canonical `ReleaseIdentity`; attempts persist that release-identity key while
  transport paths retain their backward-compatible exact wrapper identity.
- A cached pack failure is scoped to that exact persisted manifest, so a later
  complete pack can recover an issue that previously hit the page's extras
  archive. Whenever post-processing finds no match for the requested tracked
  issue, the downloaded manifest identity is attached to the terminal attempt
  and its exact release section is marked `content_mismatch` for every sibling
  IssueID. This also catches a provider button that downloads a different
  series despite containing otherwise valid comics. All mirrors from that
  proven wrong-content section are excluded while a distinct full-issue
  section remains eligible, and the same cached bytes cannot trigger an
  immediate redownload loop. Legacy path rows created before section IDs also
  inherit the mismatch when their advertised byte size matches, including new
  encrypted wrapper URLs that appear only after the first rejection;
  differently sized legacy packs and distinct modern sections remain eligible.
- Normal Wanted searches consult retained pack manifests before making another
  provider request. An exact tracked member is atomically claimed, validated by
  the ordinary post-processor, and recorded as a cached-pack acquisition;
  filesystem-safe `0-1` and Unicode fraction spellings are normalized for
  issues such as `#-1` and `#½`. Multiple exact members from one extraction
  survive a restart as independent work instead of being collapsed by their
  shared directory. Failed cached members remain exhausted so provider search
  can rotate normally.
- Candidate paths retain their exact release-section identity and resolve each
  button's size from its nearest metadata block, including malformed nested
  GetComics markup. If one split-pack section is exhausted, an untried mirror
  from a different section cannot keep the attempt falsely recoverable or be
  substituted for the requested issue range.
- The daily quality monitor rotates through stale GetComics candidates and
  rechecks their route inventory without queueing downloads. The Quality page
  shows each path and its effective state, counts externally handled routes,
  filters them separately, and provides an issue-scoped **Check paths** action.
  A scheduled monitor is coalesced when any monitor completed within the prior
  hour, while explicit manual discovery and forced scans still run immediately.
  Automatic upgrades remain limited to native paths and the existing verified
  HD/identity/archive replacement gates. Route refresh uses the configured
  candidate retry interval, while a recently checked TeraBox route is
  immediately rechecked once when persisted CLI authorization makes it native.
  Candidate discovery has a durable input generation. Library scans, provider
  catalog refreshes, quality-setting changes, and terminal attempts advance
  it; a discovery run records only the generation it actually observed, so an
  event arriving mid-run is not lost. Unchanged one-minute drains skip the
  catalog and pack-cache scans in constant time; pack maintenance still runs
  after discovery or candidate waves and during the daily monitor, with the
  retry boundary as a fallback. Idempotent quality-schema setup is cached after
  its first successful process-level check, so hot drain helpers do not repeat
  dozens of `CREATE`, `PRAGMA`, and index commits against an unchanged database.
  An empty candidate evaluation also persists the discovery generation it
  exhausted, preventing every minute from rewalking hundreds of cooling-down
  rows and their attempt history. Any invalidation or elapsed retry deadline
  makes that generation eligible for evaluation again.
- Automatic upgrading is a continuous bounded drain rather than a daily quota.
  A one-minute scheduler keeps up to 48 upgrades in flight by default and
  refills open slots until no eligible candidate remains. Cached packs fill a
  whole open-slot wave at once instead of advancing one issue per scheduler
  pass. Each selected cached member keeps a stable content identity, so
  importing or removing unrelated siblings cannot make the same rejected
  issue look like a new release on the next refill. A retained pack with no
  unambiguous exact member is not new-release evidence and cannot bypass that
  issue's measured-rejection cooldown. A terminal success,
  rejection, or provider failure advances the discovery generation and also
  requests an immediate durable refill; the minute schedule remains the
  missed-event fallback.
  Automatic refills yield while any primary issue or annual remains `Wanted`
  or `Snatched`, keeping repair and back-catalog acquisition ahead of optional
  quality replacements without discarding discovered upgrade candidates.
  Fresh failures may
  bypass their normal retry window only when a live, native, previously untried
  TeraBox path has since appeared; measured non-upgrades keep their longer
  rejection cooldown. Known SD-only pages remain visible for manual comparison
  but do not consume automatic drain slots. Upscaled-only pages follow that
  policy unless the explicit AI-upscale setting is enabled. Once one member
  proves a shared pack is SD-only, uninspected sibling rows inherit that source
  classification instead of downloading the same unsuitable release.
  Terminal searches with paths still advertised or available enter the normal
  retry cooldown. A stale untried sibling mirror cannot bypass that cooldown;
  only a native path observed after the failed attempt is recovery evidence,
  preventing the same release key from looping on every drain refill.
- Quality discovery also considers bounded issue-run packs when no exact issue
  page exists. It ignores TPBs, omnibuses, collections, books, ambiguous
  ranges, mismatched years, and mismatched volumes; shared packs are processed
  in bounded waves from one retained extraction. A full-series pack labeled
  only with the series' start year may cover later publication years when the
  exact series, volume, and requested issue range all agree; both discovery and
  final search filtering preserve and apply that rule through final mirror
  selection. Each issue-specific post-processing job admits only its requested
  Downloaded issue and retains the existing exact-member, watched-range,
  ComicVine identity, page-count, and measured-resolution gates before
  replacement.
  Once every exact issue page is cooling down, discovery falls through to a
  matching bounded pack instead of allowing the exhausted exact page to hide
  it. When a terminal outcome leaves an automatic drain wave with zero active
  candidates, that invalidation runs discovery once and queues the next
  alternative release wave. Later idle minute drains remain cheap until an
  input changes or the retry boundary expires.
  Popular-series searches inspect a deep bounded catalog window so older exact
  issues are not hidden behind hundreds of newer similarly named posts.
  Sitemap slugs preserve explicit volume numbers while restoring issue ranges,
  including mixed regular-issue-plus-annual run packs; the normal volume, year,
  exact-member, and ComicVine checks still gate every replacement.
  For a page advertising disjoint ranges, the direct candidate handoff selects
  the one range containing the requested issue. This lets the known canonical
  page bypass a redundant provider search without widening pack membership.
  Exact issue discovery accepts both Mylar's stored cover-date year and release-
  date year, covering January issues released the previous November or
  December. Series, issue number, and all final archive/ComicVine gates remain
  mandatory. Slug reconstruction likewise preserves provider year ranges so
  historical multi-year packs are checked against the real bounded span.
- Candidate-less upgrade targets receive a bounded deep GetComics search so
  valid release sections hidden behind aggregate page titles can enter the
  normal pack route. Once a concrete page is found, the attempt, comparison
  row, and all mirror outcomes are bound to that page before download. An
  unsuccessful unscoped search observes the normal candidate retry interval,
  including after it discovered and adopted a page, so the continuous drain
  cannot loop on the same aggregate result. A newly candidate-less row also
  observes a recent scoped attempt for the same issue; catalog rotation cannot
  immediately deep-search and redownload its just-rejected release.
  Candidate-less searches from one
  tracked series are serialized until their page identity is known. A verified
  bounded pack is then shared only with covered target issues from that exact
  ComicID, allowing later members to reuse the completed extraction instead of
  downloading the same aggregate once per issue. If older in-flight siblings
  predate this serialization and were created before the pack completed,
  completion of the shared pack safely defers their duplicate attempts,
  removes their temporary backups, restores Downloaded state, and lets them
  immediately reuse the cache even after a recent mirror failure. Attempts
  created after completion remain active so the cached member can finish
  post-processing without recovery racing it.
  Cached extraction bypasses transport failures only; a member that was
  downloaded and definitively rejected by measured quality or identity gates
  remains suppressed for the normal monthly recheck window. The same applies
  when post-processing proves the cached extraction contains no matching
  member: its manifest identity prevents that content failure from becoming a
  rapid retry loop while a genuinely different pack remains eligible.
- Quality upgrade searches consume their already-validated GetComics candidate
  page before any year-scoped catalog lookup or provider search. This keeps
  later-published complete runs from being missed by the issue year and avoids
  unnecessary provider throttling. Reused candidates accept HTTPS pages on
  GetComics' official `.org` and `.info` hosts, while rejecting HTTP,
  credentials, ports, and unrelated hosts.
  The quality-upgrade context is preserved through both RSS and API verifier
  paths so the one requested Downloaded issue remains eligible inside the
  otherwise read-only pack membership set.
  Post-processing applies the same exception to an ended, complete series,
  admitting only that active upgrade IssueID; an archive with no matching file
  now fails the attempt and cleans its scoped extraction instead of remaining
  indefinitely Snatched.
  A completed pack extraction is reused serially by other eligible issues from
  the same verified release page and advertised issue subrange, avoiding
  repeated large downloads without feeding an issue the wrong disjoint archive.
  The drain removes that exact scoped cache directory once no eligible or
  active upgrade still references its candidate URL, but only after any
  unmatched unique content has been verified in `Pack Extras`. Members whose
  page fingerprint is already present in the scanned library are not copied a
  second time; distinct alternates and untracked extras are preserved before
  the cache is deleted. Once the final candidate set is empty, the same
  content-verified cleanup retires six-hour-old orphan extractions whose mutable
  issue suffix no longer matches their downloader record, plus aged empty
  recovery directories; exact current references and recent paths remain.
- TeraBox paths become native only when the pinned official TeraBox CLI and its
  persisted, unexpired local authorization are present. A config whose
  `expires_at` is already past is treated as external until it is refreshed,
  preventing every upgrade from retrying a known-expired token before normal
  mirrors. CLI 1.1.0's advertised `--config`
  flag does not control its credential store, so Mylar isolates the vendor
  `terabox/config.json` layout by setting a private `HOME` and
  `XDG_CONFIG_HOME` for every subprocess. Mylar resolves only allowlisted
  HTTPS TeraBox share domains, requires the share to contain one bounded comic
  archive, follows only a bounded allowlist of unauthenticated GetComics and
  TeraBox redirect hosts before giving the CLI the final official share URL,
  upgrades a legacy HTTP hop only when its exact TeraBox host is allowlisted,
  saves that exact file ID into the CLI's isolated cloud folder, and
  downloads it as the logged-in free user. Existing exact saved cloud files
  are reused. After a restart, a complete size- and integrity-validated local
  target is also reused without downloading it again, and its exact interrupted
  work directories are removed. After a verified local transfer, Mylar records
  a durable cleanup entry and removes only that direct child of the CLI's
  private root through TeraBox's official file-management API. Failed remote
  cleanup is retried by
  the daily quality monitor and never invalidates the safe local download.
  Mylar verifies the advertised byte count and archive integrity, then
  feeds the normal ComicVine and measured-quality replacement gates. Missing
  or expired authorization fails closed and leaves the route available for
  diagnosis rather than using a third-party resolver. Within an already
  variant-restricted quality release, the explicitly authorized native TeraBox
  route is selected before CAPTCHA-limited or external-downloader mirrors.
- Repeated unlabelled releases on one GetComics page remain separate candidate
  groups, including their own sizes and mirrors. Automatic comparison chooses
  the largest advertised group, so a smaller release's host cannot be
  mislabeled or downloaded as the larger candidate. Provider capitalization
  of the `Read Online` section boundary does not merge adjacent releases.
- Rejected, unavailable, and failed release pages use the configured candidate
  retry interval instead of being excluded forever. Discovery advances to
  another exact indexed release when one is cooling down, while
  a newly live native mirror rearms only that IssueID's exhausted GetComics
  rows before search, so historical failures cannot hide a downloader that has
  since been configured. Candidates that were downloaded and measured but proved
  no better, mismatched, or structurally implausible use a 30-day retry window
  instead of consuming the automatic upgrade cap every day.
  Three failures of the same persisted route identity open an extended circuit
  breaker for seven times the configured retry interval, with a seven-day
  minimum. A genuinely new live native route can still rearm the issue. The
  configured candidate retry interval continues to bound other retries.
  Advertised variant observations count as current-format attempt history even
  when an exact-member pack download does not populate a selected-variant
  label, preventing the minute drain from immediately queueing the same
  measured rejection again. Reused local pack extractions inherit the prior
  verified selection metadata for the same release page, and a verified
  observation from one pack member also suppresses immediate retries of older
  member rows that predate variant tracking.
  Pre-variant attempt history receives one migration retry so an earlier SD
  fallback cannot hide a newly advertised HD source; that exception is capped
  at one retry even when no variant can be resolved. Catalog identity remains
  separate from the provider's resolved download-page URL so `.org` to `.info`
  redirects cannot bypass that cooldown, including for legacy attempts migrated
  from the earlier single-URL schema.
- Provider discovery and automatic queues deduplicate ComicVine IssueIDs and
  exclude StoryArc mirror copies. When legacy duplicate filenames map to the
  same IssueID, discovery prefers the metadata-complete copy so a missing year
  cannot match a modern issue with the same number, then propagates that result
  across same-library duplicates. Provider outcomes therefore cannot leave a
  stale duplicate available to retry the same dead or wrong-volume release
  while the tracked library copy remains the replacement target.
- Discovery clears stale provider metadata when a book graduates to
  `probably_keep`, and automatic selection independently requires an active
  upgrade or compare action. Historical path observations remain available for
  diagnosis without making keepers or StoryArc copies eligible for replacement.
- When one local copy of an IssueID is already a higher-quality keeper,
  discovery routes lower same-library duplicates to `local_duplicate` instead
  of searching a provider or matching a newer volume with the same issue
  number.

## Notifications and operator signals

- Telegram notifications describe the real lifecycle stage instead of treating
  `Snatched` as a completed download:
  - `QUEUED` means accepted but not downloaded and tells the owner to wait. It
    is sent only for manual searches; automatic searches suppress this
    low-value intermediate notice.
  - `RETRYING` means a source or mirror failed but automatic recovery continues.
  - `READY` means the archive passed checks, was post-processed, and reached the
    library.
  - `PING ME` means automation needs intervention and includes the exact
    IssueID to provide to an agent.
- Operational messages use consistent **Problem/Result**, **Next**, and **You**
  fields, name the actual GetComics download route when known, and reserve
  `PING ME` for work that really needs investigation. A final validation
  failure that already queued another candidate is reported as `RETRYING`, not
  as a contradictory intervention alert.
- IssueID-backed alerts use the library database as the canonical identity:
  series and issue number, volume year/version, issue title, publisher/imprint,
  publication date, and print/digital or annual/special format. Multi-issue
  completion batches keep titles and dates on each compact line, while pack
  summaries retain their common publisher/volume/format and publication span.
- Verified quality replacements use a distinct `UPGRADED` result with the
  measured before/after tier and page dimensions, page-count comparison,
  selected release variant, actual archive size, and rollback-retention state.
  Routine automatic upgrade misses and measured rejections remain quiet.
- A 15-minute watchdog sends one action alert for DDL jobs or currently
  `Snatched` issues/annuals that have made no progress for two hours. Historical
  snatch records for removed, Archived, Wanted, or Downloaded issues are never
  actionable and are ignored. Alerts are deduplicated within the running
  process.
- Successful imports arriving within 45 seconds are summarized in one `READY`
  message. Upgrade completions use the same batching path and mixed batches
  identify imports versus replacements. Pack summaries retain their issue range
  and count, so automatic recovery cannot produce bursts of per-issue queue and
  completion notices.
- Telegram requests have bounded connection/read timeouts, never include the bot
  token in HTTP failure logs, and prefer the complete text over a cover image
  when Telegram's shorter caption limit would hide useful details.

## Post-processing and metadata

- DDL downloads retain issue identity across extraction, restart recovery,
  suffix cleanup, annual handling, and alternate publisher issue numbers.
- Pack reconciliation returns advertised-but-missing members to `Wanted`,
  records failed snatch history, and credits shared or collected archives only
  after the physical file is verified.
- Requested metadata tagging and CBR-to-CBZ conversion fail closed before
  library publication. The rejected archive remains in its download location,
  the acquisition and DDL records expose the failure, and no orphan file is
  placed in the series directory. A failed manual repair leaves the existing
  downloaded file and its status untouched.
- Existing CBZ files skip redundant archive-conversion probes, while final ZIP
  integrity and expected issue checks remain mandatory.
- ComicInfo series validation accepts ComicTagger's trailing parenthesized
  volume year while still requiring the expected issue and ComicVine IssueID.
- Local DDL metadata uses ComicTagger's canonical `webLink` field so the
  ComicVine IssueID URL survives into `ComicInfo.xml` without a provider call.
- Annual repair validates the same `Series Annual` value it writes, and tagged
  files retain their pre-tagging permission mode before normal configured
  permission enforcement runs.
- When an archive contains both source-folder and root metadata, acquisition
  validation treats ComicTagger's root `ComicInfo.xml` as authoritative.
- ComicTagger can preserve RAR archive comments when exporting to CBZ.
- Library repair paths use per-archive locking and backup-first operations to
  avoid concurrent or partial metadata rewrites.

## UI, API, and pull-list behavior

- DDL pack controls are exposed in the settings UI and may be overridden per
  watched series.
- API refresh operations retain the series year needed to resolve exact issue
  metadata.
- Weekly pull-list rendering tolerates incomplete provider rows rather than
  breaking the page, and dated weekly packs participate in exact-issue fallback
  searches.
- Web maintenance endpoints support the fork's bounded metadata and archive
  repair workflows.
- Expanded search results submit the currently edited library location and
  book type for that specific result; multiple open editors no longer share
  element state. Bulk metatagging reports completion without relying on a
  nonexistent single-series object.
- Search renders its page before contacting ComicVine, fetches only the visible
  DataTables page with one relevance-ranked `offset` plus `limit` request,
  caches identical pages for one hour, and uses one shared rate limiter with
  bounded timeouts and transient retries. Results are ranked by normalized
  title, requested year, series shape, and publisher affinity learned from the
  local library. Lower-affinity editions are collapsed only when an exact
  preferred-publisher match exists, with a UI control that restores every
  provider result. Expired result rows are pruned instead of accumulating.
- Search uses stale-while-revalidate for recently expired pages, coalesces
  duplicate refreshes, loads later result pages only when requested, and aborts
  superseded browser requests. Cache and ranking state are visible without
  blocking new searches.
- Pull List reads cached weekly snapshots without running provider work or
  auto-adding series during a GET. Missing and manually recreated weeks use a
  deduplicated background job, display the latest cached snapshot when useful,
  and expose progress without freezing the page.
- Pull List distinguishes a fast local-status reload from a real provider
  refresh. Provider refreshes poll their background job and reload on
  completion, each refreshed snapshot records its own timestamp, and the
  toolbar wraps instead of clipping actions.
- Pull List always shows the provider snapshot time, scheduler state, next run,
  and latest refresh result. It warns when the scheduler is paused, the current
  snapshot exceeds two expected refresh intervals, the provider is offline, or
  the latest refresh failed, with direct recovery links. Explicit provider
  failures now fail the durable background job instead of looking successful.
- Pull List status reconciliation prefers the provider IssueID and safely falls
  back to exact ComicID plus parsed issue number when early provider rows omit
  or lag the IssueID. This keeps already downloaded regular issues and annuals
  accurate without title-based cross-volume matching.
- UI event refreshes target rows by explicit comic and issue attributes rather
  than rescanning the entire document body. Bursty table updates are debounced.
- Visible issue rows poll one bounded status endpoint rather than refreshing a
  whole table. Pull List uses paginated DataTables rendering and native lazy
  image decoding without applying layout containment to table rows.
- The fixed desktop header uses the available viewport width and compact link
  spacing so Search, Wanted, Acquisition, and Settings no longer overlap. Its
  stylesheet URL follows the file modification timestamp so browser caches do
  not preserve an obsolete layout after a custom image update.
- Compressible HTML, JSON, JavaScript, CSS, and SVG responses use HTTP gzip;
  this is especially material for the action-rich Pull List page.
- Shared frontend helpers register optional DataTables sort extensions only on
  pages that have loaded DataTables, avoiding a console exception on ordinary
  pages such as Health. The shared helper URL follows its own modification
  timestamp so existing browser sessions cannot retain a broken older copy.
- Queue and History perform filter, sort, count, and pagination in SQLite.
  Queue tolerates historical DDL rows without a recorded size instead of
  failing the page. Comic detail views use cacheable cover URLs and enqueue
  directory rescans instead of walking storage and rescanning inline.
- Linked annual series are rescanned from their exact sibling annual folders,
  and files outside the parent series directory retain an absolute location.
  This prevents already-post-processed annuals from drifting back to Wanted or
  Archived merely because the parent series was rescanned.
- Comic detail covers use persistent, content-versioned 263x400 WebP
  thumbnails. Immutable thumbnail responses are cached for one year, while
  unversioned interface assets use bounded revalidation; stale thumbnail
  versions are pruned by daily maintenance.
- The writable destination/configuration probe runs as a leased startup
  background job instead of delaying the first Home request.
- A unified Health page gives Mylar one green/yellow/red verdict backed by
  current DDL and durable-job state, stranded-work recovery candidates,
  current issue and annual failures, final archive validation, Pull List
  freshness, provider-catalog coverage, daily maintenance and SQLite results,
  comics-storage availability/free space, watchdog scheduling, and measured
  frontend performance. Active incidents are separated from retained failure
  history; jobs and issues open readable transition/provider/validation
  drill-downs instead of raw JSON. The prior `/acquisition` route remains a
  compatibility entry point, and a navbar status dot links to `/health`.
  The snapshot also reports the five-minute self-heal scheduler and current
  host-scoped provider cooldowns. Active quality-upgrade attempts participate
  in the active-work total and table, and storage usage becomes a health signal
  before the library volume is exhausted (yellow at 95% used or 100 GB free;
  red at 99% used or 20 GB free).
- Route and SQL aggregates persist p50, p95, and p99 latency, route error
  counts, and current-versus-prior 24-hour comparisons. The Health view keeps
  high-percentile outliers visible even when average response time looks fast.
- Wanted issue management shows the last provider outcome, reason, retry
  boundary, active acquisition job, final archive validation, and bounded
  decision history.
- An issue-scoped **Force Search** reopens recorded provider miss boundaries
  while preserving their history, then runs the normal automatic acquisition.
  The same route resolves both ordinary and annual IssueIDs.
  Scheduled Wanted scans still honor the boundary, avoiding provider churn
  while allowing newly indexed or newly matchable releases to be checked
  immediately on operator request.

## Acquisition coordination and database performance

- GetComics' complete Yoast post-sitemap inventory refreshes into a persistent
  local provider catalog. The first crawl is resumable and processes changed
  shards in bounded hourly batches; after full coverage, a six-hour freshness
  guard limits normal work to the sitemap index, changed/new shards, and three
  recent All Comic List pages used to retain exact human-facing titles. Shard
  progress, coverage, errors, and last complete refresh persist in SQLite, and
  stale catalog rows remain usable during provider failures. Only DC, Marvel,
  and Other Comics post categories are indexed. Exact searches consult the
  catalog before predictable URLs or WordPress search, while release-page and
  archive validation remain mandatory before queueing or importing anything.
  Legacy sitemap slugs with no embedded release year remain eligible for exact
  series/issue matching, preventing older decimal issues such as `#1.5` from
  being hidden merely because their page was published in a later year. Exact
  legacy decimal slugs also regain their punctuation before final matching, so
  `1-5` is not misread as issue `#5` or a range when ComicVine requests `#1.5`.
- Exact-series collection titles in the local catalog can be inspected as a
  bounded fallback when their sitemap title omits the issue range. Mylar
  verifies the canonical page and requires one unambiguous, explicitly
  advertised series/range identity before the existing pack matcher can queue
  it; a generic collected edition cannot pass on title alone.
- Dated weekly pages follow a uniquely matched issue's own GetComics release
  page before considering a multi-title publisher pack. Once ordinary release
  candidates are exhausted, the weekly fallback skips that possibly broken
  page and range-inspects the canonical publisher archive instead. Unnumbered
  standalone annual labels can prove issue `#1`, and alternate WebP publisher
  packs do not make the canonical JPG pack falsely ambiguous.
- Exact-looking GetComics issues no longer bypass the store-date gate when the
  early post date instead matches another watched volume with the same series
  name and issue number. Failed numeric post IDs also normalize the search
  page's `post-` prefix, preventing a rejected page from reappearing under an
  alias and blocking the weekly-pack fallback.
- Exact remote-archive members are keyed by provider release, watched series,
  and ComicVine IssueID. Multiple requested issues extracted from one pack can
  therefore retain independent queue histories instead of a later member
  overwriting an active or completed sibling row. If a failed native full-pack
  route falls through to an exact remote member, the superseded parent row is
  closed before the child continues so restart recovery cannot replay a phantom
  pack download.
- A completed exact-member row can prove the same range archive for a later
  sibling issue. Mylar reopens only allowlisted HTTPS GetComics archive hosts,
  reparses the archive directory, and requires one bounded member with the exact
  watched series, issue number, and year before queueing it. This avoids a new
  GetComics discovery request for every member of an already-proven run while
  keeping the existing fail-closed identity and CRC checks.
- Series rescans use an archive's explicit ComicVine IssueID to disambiguate
  annuals that reuse issue number `#1` across yearly release volumes. A newer
  annual can no longer overwrite an older annual's database location merely
  because both years appear in the filename.
- TeraBox, Rootz, VikingFile, DataNodes, and FileQ mirrors are recognized and
  passed to JDownloader when JD2 is configured. TeraBox uses its native official
  CLI route instead once local authorization is present; the remaining external
  hosts are skipped when JD2 is unavailable instead of creating DDL jobs with no
  downloader path. Existing Main, Mirror, Mega, MediaFire, PixelDrain, and
  remote-ZIP routes are unchanged.
- JDownloader submissions send every release mirror in one deep-decrypt job so
  JD2 can deduplicate and fail over internally. Its REST queries use numeric job
  UUIDs and the API's `queryParams` contract, expose finished downloads to the
  queue, normalize terminal offline/no-account states, and reject malformed job
  IDs without issuing a remote request. Native Main, Mirror, Mega, MediaFire,
  and PixelDrain selections retain their existing downloaders even after a
  different candidate in the release has failed; JD2 handles only a selected
  host without a native route. A terminal JD2 failure also closes the active
  quality attempt, restores the issue's
  Downloaded state, and discards its temporary replacement backup. For an
  ordinary acquisition, a terminal or disappeared JD2 job returns a Snatched
  issue or annual to Wanted when no sibling download remains active, preventing
  the failed external route from stranding the queue.
- Search, pull, maintenance, series-rescan, and acquisition batch work use a
  persistent SQLite worker queue with registered handlers, owner-scoped leases,
  periodic heartbeats, bounded retry delays, priorities, attempt limits, and an
  append-only transition history. Duplicate producers cannot fan out the same
  issue or pull refresh. Registered jobs interrupted by a service restart are
  requeued and resumed instead of being converted into failures, while unknown
  legacy daemon jobs still fail closed because their Python callables cannot be
  reconstructed safely.
- A queued series rescan whose comic was deleted or whose library location was
  cleared before execution completes as a documented skip instead of crashing
  the worker on a `None` path. The startup library-write probe uses a private
  temporary directory and always removes it, avoiding the expected-missing
  `.zzz_check` warning and residue.
- Acquisition search reservations persist their complete queue payload before
  the in-memory handoff. Queued, dispatched, running, and delayed provider
  retries are rehydrated after restart; batch producers such as Pull List,
  mark-Wanted, missing-series, skipped-to-Wanted, and post-import searches also
  enter the durable queue before they fan out per-issue work.
- Stranded-issue detection matches the exact durable `acquire:<IssueID>` job
  key instead of searching arbitrary JSON payload substrings, preventing an
  unrelated longer IssueID from hiding an actionable Snatched issue.
- A five-minute acquisition self-healer reclaims stale running or dispatched
  durable leases while leaving intentionally delayed queued jobs at their
  persisted wake-up time. An aged DDL `Snatched` issue or annual is restored to
  `Wanted` and immediately redispatched only when it has no active DDL row, no
  completed download awaiting post-processing, and no live acquisition owner.
  The recovery is appended to the acquisition decision history. Latest
  provider misses are likewise reawakened only after their stored retry
  boundary expires, with at most one issue per series queued on each pass so
  pack-enabled series cannot fan out duplicate work.
- Provider misses and transient failures persist per canonical release identity,
  provider, and search mode. Automatic searches respect retry boundaries while
  manual searches can override them.
- Failed-release rotation preserves the complete hashed catalog identity. One
  rejected catalog page cannot collapse to a generic prefix and hide every
  other exact catalog candidate for the series.
- Providers with sufficient recent evidence are adaptively ordered by a
  smoothed success score; configured order remains the tie-breaker and providers
  without evidence are not penalized.
- Series, year, issue, volume, annual, and edition identity share one canonical
  normalization path across provider matching, queue ownership, and final
  ComicInfo validation. Punctuation, Unicode, decimal, and fraction variants no
  longer create separate identities.
- A download cannot become `Downloaded` until archive integrity, page presence,
  issue number, series, and ComicVine IssueID checks pass when metadata is
  enabled. ZIP payloads mislabeled by releases as `.cbr` are atomically
  normalized to `.cbz` before metadata tagging, while real RAR archives retain
  the normal ComicTagger conversion path. A failed gate closes both the issue
  and snatch state as `Failed` and records the exact reason.
- The final publication gate now rejects cover-only archives, any explicitly
  collected release acquired for a standard issue, implausibly short collected
  editions, and page payloads that exactly duplicate a different
  ComicVine IssueID. Content fingerprints ignore filenames and mutable
  ComicInfo metadata, are refreshed by library scans, and are recorded
  immediately after every accepted import so a retagged wrong book cannot hide
  behind the expected IssueID. A rejected DDL release is persisted as failed
  and the issue is durably requeued so the next distinct candidate is tried
  instead of leaving the repair stranded in `Failed`.
- A provider page's advertised issue range can no longer make one named archive
  satisfy every sibling IssueID. Single-file pack fan-out now requires positive
  range or collection evidence from the downloaded filename; otherwise Mylar
  keeps only the validated trigger, returns unresolved siblings to `Wanted`,
  and exhausts that exact release.
- Legacy GetComics pages that hide several individually named books behind one
  advertised range now inspect only streamed main-server response headers and
  select a file when its decoded filename uniquely matches the requested issue
  title. The selected route becomes an exact member, so pack siblings are not
  marked Snatched and each archive still passes normal final validation. Those
  bounded header probes join the shared host-pacing wait after a release page
  is selected, instead of silently degrading back to ambiguous pack handling.
  Exact-member DDL rows are scoped by both watched series and IssueID so books
  exposed by the same provider page retain independent restart-safe history.
- Health integrity alerts now describe only failures whose issue or annual is
  still a current Downloaded/Archived item. A later successful quality-monitor
  run resolves an earlier scan-race warning while retaining the failed job in
  history for audit.
- SQLite uses WAL, a 20-second busy timeout, targeted query indexes, bounded
  ephemeral retention, and consistent online-backup snapshots. Maintenance can
  checkpoint and compact reclaimable pages during an operator-chosen quiet
  window.
- Fork-owned schema changes use a contiguous, checksum-verified migration
  ledger. A pending migration runs once inside `BEGIN IMMEDIATE`, records its
  version in the same transaction, and must pass `PRAGMA quick_check` before it
  commits. Existing databases receive a verified pre-migration SQLite backup
  when a backup location is configured. Unknown versions, ledger gaps, edited
  migration history, backup failures, and migration exceptions fail startup
  closed instead of leaving the service on a partially understood schema.
  Migration 1 adopts the existing fork runtime tables; future migrations must
  be appended rather than changing an applied migration.
- Bounded in-memory route and normalized SQL telemetry identifies slow paths
  without persisting request parameters. A daily leased maintenance job flushes
  aggregates, prunes expired cache/telemetry, performs `quick_check`, recovers
  only abandoned job leases, and samples archives in
  least-recently-validated order so integrity coverage rotates through the
  library instead of repeating the same newest files. It also
  analyzes/checkpoints the database and creates a verified rotating SQLite
  backup.
- A deterministic acquisition harness runs the real durable search queue,
  provider handoff, range-capable remote-ZIP downloader, post-processing, final
  validation, and library publication without public network traffic. It covers
  an ordinary Wanted issue, an accepted resolution upgrade with a verified
  rollback copy, a wrong-identity replacement rejected before publication, and
  cached-pack fan-out that imports every tracked member in one batch. Additional
  end-to-end fixtures and route performance budgets cover numbered annuals,
  stable job ownership, provider outcomes, cached Pull List rendering, and
  asynchronous Search behavior.
- Fault-injection coverage exercises stale and delayed leases, orphaned DDL
  snatches, active/completed-download safety boundaries, expired provider
  cooldowns, real HTTP 429 responses, clean-session recovery, and host-isolated
  circuit breaking. Existing interrupted-range, missing-pack-member, and
  restart-recovery scenarios remain part of the same acquisition regression
  surface.

## Build and deployment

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

The fork also carries a pinned local Dockerfile and a custom image workflow that
publishes `ghcr.io/feedthejim/mylar3:custom` plus an immutable
`sha-<git-commit>` tag. A `custom` push runs the complete regression suite once,
reuses pip and Docker build caches, builds the native ARM64 image, and starts the
built image for an HTTP health smoke test before either tag is published. The
four-lane Windows/Linux and minimum/maximum-Python smoke matrix runs weekly,
manually, and on non-main feature branches instead of blocking every personal
deployment. The image overlays the complete `mylar/` package and default
interface directory so backend and frontend changes ship together. Live
deployment is validated separately from committing and pushing source changes.

## Maintenance and repair tooling

The `utilities/` directory contains personal, backup-first tools that are not
part of upstream Mylar:

- print one compact, read-only live snapshot that separates primary Wanted and
  Snatched work, DDL activity, background jobs, quality upgrades, health
  signals, the running image revision, and SQLite integrity;
- audit library metadata, page/archive integrity, and Codex extras;
- build a read-only, sortable CBZ quality inventory from interior-page image
  resolution, with separate upgrade and repair priorities;
- back up only the archives targeted by a repair;
- canonicalize and reconcile `ComicInfo.xml` against the live Mylar schema;
- repair metadata series fields and extra-page corruption;
- remove a proven corrupt ZIP member without broad archive cleanup;
- touch repaired archives when a downstream rescan requires an mtime change.

Repair reports committed as JSON document specific completed maintenance runs;
they do not contain the live Mylar database, credentials, or private runtime
configuration.

Run `python3 utilities/mylar_state.py` from the Docker host for the compact live
snapshot. Use `--no-docker --url <mylar-url>` when only the read-only HTTP view
is available.

## Verification

The concise acquisition state map, ownership boundaries, invariants, and
module-to-focused-test routing live in
[`docs/acquisition-architecture.md`](docs/acquisition-architecture.md).

GetComics regression cases are prioritized from issues currently marked Wanted
or Missing in the deployed Mylar database. Keep representative coverage for
high-impact series plus volume collisions, punctuation, decimal issues, issue
zero, named issues, and TPB/HC/GN book types; do not copy the database into the
repository.

Run the focused regression suite with:

```bash
.venv/bin/python -m pytest -q tests/test_provider_catalog.py tests/test_getcomics_pack.py tests/test_search_filer.py
```

Run the acquisition and schema safety gates directly with:

```bash
PYTHONPATH=lib .venv/bin/python -m pytest -q tests/test_acquisition_e2e.py tests/test_schema_migrations.py
```

The fork adds focused regression coverage for DDL hosts and queues, pack
selection and extraction, restart recovery, post-processing, metadata repairs,
notifications, weekly pulls, API refreshes, and verified file operations. These
tests are a safety net for fork-specific behavior; live queue, archive, database,
and service checks are still required for deployment-sensitive changes.
