# Architecture

## V2 data flow

```mermaid
flowchart TB
    T[Tidarr] -->|Catalog editions| W
    L[Lidarr] -->|Library metadata| W
    L -.->|Verify Upgrade| P
    W[Discovery worker] -->|Evidence| DB[(SQLite)]
    DB -->|Queue| W
    P[Web portal] -->|Choices| DB
    DB -->|Results| P
    classDef provider fill:#163248,stroke:#7ac5ee,color:#edf8ff
    classDef service fill:#183c30,stroke:#9be7b6,color:#edf5ef
    classDef store fill:#42341c,stroke:#efca83,color:#fff2d6
    class L,T provider
    class W,P service
    class DB store
```

[The runtime](../src/music_upgrader/v2_runtime.py) serves the portal and optionally starts one [sync worker](../src/music_upgrader/v2_sync.py). Provider access is read-only. The worker writes local jobs, request charges, evidence and deadlines. Browser links open external services under the user's control.

1. **Establish the baseline.** Lidarr supplies tracks, file associations, codecs, bit depths and sample rates. Missing file links and unknown quality have different recovery paths. A complete 24-bit FLAC baseline needs no catalog comparison.
2. **Compare editions.** The [matcher](../src/music_upgrader/offline_discovery.py) assesses identity, recording versions, track alignment and catalog quality separately. A matching title alone cannot establish an upgrade.
3. **Save evidence.** The [store](../src/music_upgrader/offline_store.py) retains snapshots and candidate metadata. A versioned decision can be recomputed from saved evidence without repeating the search.
4. **Apply choices.** The [choice rules](../src/music_upgrader/offline_choices.py) evaluate the latest evidence and owner decisions before pagination. A raw review result may have no actionable improvement. Mixed-quality libraries need evidence of a gain without sacrificing quality on other paired tracks.
5. **Verify a replacement.** The portal reads Lidarr again. A verified separate edition is recorded against the specific offer without replacing the original snapshot. Accepted editions can have different track lists. Omitted library tracks remain visible as warnings. See [verification criteria](v2-service.md#daily-use).

A manual preview is separate from the last saved result. A queued preview temporarily takes precedence in the UI. An exception needs a decision, while a clear match can complete automatically. Request history survives retirement of the Watchlist. [Scheduling](v2-service.md#enable-read-only-discovery) now uses ordinary discovery deadlines.

## Legacy V1 architecture

The remaining sections apply only to the V1 coordinator.

```mermaid
flowchart LR
    Browser[Browser] --> API[Python / Flask + Waitress]
    CLI[HTTP CLI] --> API
    API --> DB[(SQLite)]
    API --> Catalog[Lidarr library metadata / Tidarr Tidal catalog]
    API --> Tidarr[Existing Tidarr download queue]
    Tidarr --> Staging[Shared staging files]
    Staging --> Verify[Mutagen + FFmpeg verification]
    Verify --> Reports[Manifests and reports]
    API -->|Explicit Accept import| Lidarr[Lidarr manual import]
```

## Components and files

Application paths are relative to `src/music_upgrader/`. The `migrations/`, `tests/` and `scripts/` directories are at the repository root.

| Path | Responsibility |
| --- | --- |
| `web.py`, `templates/`, `static/` | Authenticated web/API, server-rendered UI and local assets |
| `planning.py`, `metadata.py`, `discovery.py` | Selections, snapshots, automatic matching and saved scans |
| `acquisition.py`, `worker.py` | Durable sequential jobs and existing Tidarr adapter |
| `policy.py`, `capture.py`, `imports.py` | Measurements, artifact evidence, explicit imports and scoped cleanup |
| `cli.py` | HTTP client; no direct server database or artifact access |
| `migrations/` | Ordered transactional SQLite migrations. [Schema 17](../migrations/017-tidal-request-watchlist.sql) adds the Tidal request watchlist. |
| `tests/`, `scripts/` | Synthetic tests, maintenance and build tools |

The coordinator has three polling threads in one process: download/import polling, Tidal discovery, and independent Lidarr synchronization. Slow catalog reads do not hold up download polling. A persisted catalog policy and batch scheduler govern background discovery; interactive metadata reads retain priority but honor source cooldowns. SQLite retains scans, batches, request history, confirmations, attempts and decisions; no external task service is required. A process lock prevents two coordinators owning one database.

## Quality policy

- Request MAX stereo and exclude Atmos; measure actual files and full decoding afterward.
- Lossy to lossless can qualify when edition requirements are met. Independently verified tracks may be explicitly imported as a partial upgrade; missing or failed tracks retain their existing library files.
- A lossless resolution increase qualifies only when neither bit depth nor sample rate decreases. Other combinations require review.
- Catalog labels and Lidarr-reported baseline properties are not independent proof of delivered audio quality or mastering provenance.
- Automatic matching separates identity, coverage and quality. `track_matching.py` compares validated MusicBrainz release-group IDs when both records provide them. Tidal ordinarily supplies no such identifier. Lidarr release IDs identify editions within the album. Unique normalized tracks anchor the alignment, followed by unambiguous close spellings. Coverage measures matched originals against library tracks, so extras do not reduce it. At least 80% coverage and compatible artist credits can identify an album. Approval still requires complete original coverage, compatible versions and stereo/no-Atmos evidence. Explicit/clean differences and catalog streaming-availability flags are retained as warnings. Duration differences support ambiguous spellings and never veto identity independently. Ambiguity requires intervention. Existing MP3/AAC files do not need reported bit depth; delivered lossless audio still requires measured resolution and full decoding.

Candidate discovery targets lossy-to-lossless possibilities and standard-resolution lossless albums with matching hi-res catalog editions. It temporarily skips active plans, checks imported albums again when due, and suppresses unchanged rejected editions while continuing periodic discovery. Saved candidate editions are revalidated before confirmation.

## State and storage

Each captured artifact has a unique directory and manifest. The database resides at the configured path; its sibling `<database-name>-candidate-storage` contains workspace/artifacts. Shared Tidarr output is observed in place rather than copied into another worker.

The 20 GiB admission budget includes tracked staging, retained artifacts and attributable Tidarr temporary data. It is not a filesystem quota on all shared Tidarr activity. Manually preserved copies require manual deletion.

Alternate track layouts retain the entire edition. A reviewed release switch uses the Lidarr album and its release-specific track list. Fresh track assignments, file evidence, target release and library state are bound to the review token. The selected release and every imported track must be present after the switch before cleanup.

Verified results wait for an explicit owner decision. Accepted imports are recorded before submission; uncertain submissions are not blindly retried. Import completion requires a matching resulting Lidarr inventory, not merely a completed command. Rejection records history before cleanup. Cleanup compares full hashes or saved FLAC audio-frame fingerprints, so normal tag edits can be tolerated without deleting different audio. Temporary cleanup failures retry up to three times; changed/unproven files remain for review.

## Review and discovery

Measure each delivered attempt; preserve uncertain imports for review. Catalog region, edition availability and Tidarr authentication can affect delivered quality.

Import mapping review reads Lidarr identification and the current library release without submitting a command. Explicit reviewed acceptance requires one-to-one coverage for every selected verified file and its selected library track, the current review token, unchanged verification evidence and library baseline. Partial imports and reviewed mappings target the current release with release switching disabled. Partial post-import verification checks only submitted track IDs/qualities while checking unselected library file associations are unchanged. Cleanup is limited to confirmed imported paths. Missing-track retries are separate durable jobs with target IDs, parent lineage and refreshed baselines in authorization JSON; prior staged-file hashes guard against unintended writes. UI password changes save an owner-only hash beside the database; the read-only bootstrap remains the fallback when no override exists.

Library enumeration uses one bulk Lidarr inventory refresh every five minutes. Reconciliation adds new available albums to the selected scan and marks removed albums unavailable while retaining their evidence. The full library total is separate from finished metadata attempts, queued work and exclusions.

By default, Tidal discovery and stale rechecks share one persisted schedule: up to 10 distinct albums per batch, followed by a random 45–90 minute wait measured from batch completion. Queue priority is missing/never-successful catalog data first, explicit rechecks next, and stale successful results oldest first. Due technical retries use the same scheduled batches. Lower-quality existing files break ties: lossy, unknown, 16-bit lossless, then higher-resolution lossless. Fresh results wait for the configured recheck interval unless explicitly queued or meaningfully invalidated. Startup, inventory reconciliation and Queue Tidal recheck queue work without bypassing the schedule. Batches, progress and cooldowns survive restart. Active-plan and unavailable exclusions remain in force. Imported albums return to periodic discovery; unchanged rejected edition evidence suppresses recommendations rather than future checks.

Background Tidal requests are spaced at least five seconds apart and each batch permits at most 60 outbound catalog requests, including retries. A 429 suspends background catalog traffic for at least 90 minutes; repeated rate limits increase the backoff to 3, 6, 12 and 24 hours. A longer upstream Retry-After is always honored. A clean completed batch reduces the penalty gradually. These are conservative coordinator policies, not a guaranteed Tidal quota or a guarantee against account restrictions. Direct Tidarr browsing also uses upstream capacity but is outside coordinator request accounting.

SQLite retains 30 days of sanitized request history: time, endpoint category, album association, interactive/background origin, status, duration and retry delay. Credentials, headers, response bodies and search text are excluded. Cache hits and locally deferred work are distinct from outbound requests. Completed lookup steps are reused across cooldowns, previous edition matches are tried before another search, and identical concurrent lookups share their in-flight work. Existing edition identity, track and import safeguards still apply.


## Backlog review decisions

`backlog.py` classifies saved discovery evidence and stores reversible resolution decisions in schema-16 preview/batch/resolution tables. Read-only scan projection adds human-work buckets and decision metadata; it does not overwrite discovery state. Scheduled rechecks therefore retain their normal eligibility and pacing. Fingerprints omit observation timestamps, ordering noise and transient source failures while retaining meaningful baseline, plausible catalog edition, country and upgrade-rule facts. Unchanged completed findings stay resolved; changed evidence reopens the item. Preview/apply/undo do not perform catalog calls or authorize downloads/imports. The owner explicitly applies previewed recommendations; deployment does not bulk-resolve records.

## Progress observations

The database retains append-only album check observations, periodic progress snapshots and saved batch timing evidence. Current-scan timestamped results seed observations idempotently; estimated provenance is preserved and historical scans remain unchanged. Successful and failed live completions record events alongside saved result changes. Skips, source cooldowns and local yields do not count as completed checks. Worker recording runs independently of visits to Status, including idle/cooldown periods; Status aggregation itself is read-only. Saved deadlines support schedule health without assuming a fixed hourly throughput. Snapshot gaps and periods before tracking are unknown rather than fabricated backlog history. Request audit metrics remain a separate data set from album events.

## Independent Lidarr synchronization

The coordinator maintains a current Lidarr album/file metadata cache and persisted inventory/attempt/success/error state. One bounded worker refreshes inventory and artist-level bulk file metadata on a five-minute target; large libraries or failures can exceed that target. Previous successful values survive failures and restarts, with freshness reported separately from incomplete properties. Interactive deferrals leave work pending without recording failures. Lidarr and Tidal use separate interactive-priority gates so a Tidal cooldown cannot defer Lidarr synchronization. Freshness records reads from Lidarr, not filesystem measurements. Historical review snapshots are preserved; confirmation and import still fetch fresh evidence.

Tidal discovery uses the saved file baseline and reads full track identity when matching. Missing or stale baselines wait for Lidarr without spending a new catalog batch slot. Quality-only changes reevaluate saved matching catalog evidence locally; identity changes queue normal catalog work. Local reevaluation never advances Tidal check dates, request counts or throughput history. Old combined-check history remains legacy evidence rather than newly measured Tidal-only activity.

The authenticated landing page redirects to `/upgrades`. The queue combines saved scan results and plan attempts in `upgrade_queue.py`. It checks local staged evidence without contacting a provider. A link to a job opens the corresponding plan attempt. The display counts in `plan_display.py` distinguish completed transfers from measured eligibility, partial coverage and reviewable files. The HTTP API retains its original fields.

The `/find` page searches saved Lidarr album summaries. The artist picker at `/library` retains its original source and refresh behavior. Advanced results at `/candidates` keep filters and sorting. The browser stores selected album IDs per scan in tab storage when available. Review lists every submitted ID and the server checks membership and eligibility again before plan creation. Whole-scan backlog review remains separate.

Rechecks continue automatically under the saved discovery schedule. Status separates Lidarr freshness from Tidal scheduling, history, cooldowns and request activity. Startup automatically queues discovery.

Discovery/login preferences, per-batch settings snapshots and hashed persistent browser sessions survive restarts. Connection credentials remain outside SQLite in an owner-only atomic configuration file. A shared-read/exclusive-write configuration gate keeps normal workers concurrent while switching all clients only at idle. Origin changes invalidate current discovery projections and refresh library inventory; historical snapshots and external-operation history remain intact.

Check events retain independent source provenance; backlog snapshots retain definition versions and transition evidence. Tidal events explicitly identify their source; seed events remain legacy regardless of timestamp accuracy. Backlog snapshots use the first-success definition. Verified deployment evidence may classify otherwise unknown historical snapshots without changing their values; the transition precision remains approximate. UTC storage is independent of Eastern display formatting.

History deletion uses presentation tombstones in `history_deletions`. Completed visible History is derived separately from raw attempt_history, preserving all operational evidence and discovery safeguards. Lifecycle changes and acquisition claims serialize through BEGIN IMMEDIATE so abandoning queued work cannot race into an external submission. Archived plans without attempts have stable per-album history identifiers; completed jobs retain stable per-job identifiers.

## Missing catalog requests

Tidal add requests store a timestamped metadata snapshot and source MusicBrainz IDs per plan album, independently of edition confirmation and acquisition eligibility. A single pending request is retained per album; later edition selection resolves it while preserving history. The external Airtable form has no submission callback: only the owner’s explicit confirmation records a submitted request. Existing Lidarr metadata supplies the album date and the label from one unambiguous monitored release. Distributor is left blank unless supplied by the owner.

## Plan lookup reconciliation

Schema 15 stores complete paired plan observations in `plan_lookup_evidence`, deduplicated by library album, catalog country, Tidal edition and original observation time. Manual and automatic plan comparisons update discovery success independently of edition eligibility. A current-country projection applies to the current discovery scan, preserving plan exclusions and unrelated or newer failures. Saved observations are backfilled with their original times and saved-plan provenance; existing backlog snapshots and HTTP request totals are unchanged. New manual observations have a separate chart series.
