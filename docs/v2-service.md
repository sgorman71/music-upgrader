# Music Upgrader V2

V2 runs one password-protected portal by default. Its optional worker reads provider metadata and updates local discovery state. It owns a separate SQLite file. Lidarr owns library management, Tidarr provides the catalog and handles downloads, and Music Audit handles file verification and repairs. The v1 CLI, planning, acquisition and import APIs are absent from this image.

Use [Daily use](#daily-use) for album decisions, [Guided matching](#guided-matching) for the missing queue and [Build and start](#build-and-start) for installation.

## Password-free private access

With `--no-password`, anyone who can reach the portal can change decisions and settings. Keep the listener on a trusted private network. The password hash is ignored. Keep the session secret stable for browser-specific form protection across restarts. If a form expires, reopen the page and repeat the action. Remove the flag to restore password authentication with the configured hash.

## Daily use

### Library and album links

Album shortcuts open in new tabs. **View in Lidarr** requires `--enable-sync`. The Lidarr origin must be reachable from the browser. Older records without a saved MusicBrainz release group ID use one read from Lidarr when clicked. Removed records disable the Lidarr shortcut. Configure `--tidarr-search` with a `{query}` placeholder for the artist and album title. Set `--tidarr-edition` with `{id}` for direct edition links. Without it, the portal falls back to the configured search or reports that the link is unavailable.

Library hides records removed from the Lidarr inventory of albums with files. Old links retain the last known quality and history. The Library filter shows only outcomes with results across all pages of your current artist or album search. **All Outcomes** is always available. **Comparison Pending** includes first checks, incomplete searches and missing edition details. The tooltip explains which applies. **Missing from Tidarr** means a completed search yielded no matching edition. Check the tooltip or open the album for the reason and recheck status. Eligibility times are the earliest scheduled opportunity. Tidarr limits and other queued albums can delay the check.

![Library search and outcome filters above albums with upgrade, review and missing results](images/library.png)

Library separates **Lidarr Track Coverage Incomplete** (missing track records, counts or file links) from **Lidarr Quality Unknown** (missing or unsupported file properties). The format beside the title describes the files on record. Discovery refreshes unverified imported albums from Lidarr even when the Tidarr budget is exhausted. Verified 24-bit FLAC albums skip catalog checks.

All portal timestamps use America/New_York and show EST or EDT for the displayed date. Stored timestamps and scheduling intervals are unchanged.

Album lists show up to 15 results per page. Enter a page number and press Enter to jump while keeping filters. Hover over or focus a Library result’s status to see its meaning.

### Upgrades and verification

Upgrades compares your files with catalog quality. Open the edition in Tidarr to download it, or keep your current copy to hide that offer. A click never confirms an import. After Lidarr reports a library change, discovery reevaluates file quality. Verified 24-bit FLAC albums skip catalog work.

**Verify Upgrade** requires `--enable-sync`. Pausing the queue still allows this direct Lidarr check, subject to Lidarr backoff. After Lidarr imports a replacement or a separate edition, select **Verify Upgrade** on Upgrades or the album page. If you see **Tidarr link not configured**, set `--tidarr-edition` to a trusted browser URL template containing `{id}`. Verification works without that link. This reads the current Lidarr album, tracks and files directly without a Tidarr search.

- If the original remains unchanged, verification also checks the same artist’s imported albums. A separate edition must uniquely match the offered title and version, track positions and titles, have distinct files for every track, and improve on both saved and current quality. Conflicting recording identifiers or durations can prevent verification.
- **Upgrade verified · Separate edition** links to the imported copy. The original keeps its own quality and schedule. Only that offer is hidden. Each inventory refresh checks the separate album and reads its file metadata once per distinct verified album. Removal or a change in the album fingerprint or file evidence reopens the offer if it still qualifies. Decision history retains the earlier result.
- The replacement can have a different track count. For an accepted edition, the imported titles must cover that edition exactly, with a distinct file for each track. Additional tracks on the monitored Lidarr release without files appear as omissions in the verification warning and decision history. Automatic offers still require complete Lidarr coverage.
- Complete 24-bit FLAC replacements reach Max Quality Obtained. Moving from lossy files to 16-bit FLAC or increasing the sample rate at the same FLAC bit depth schedules another check in 30–60 days. For a sample rate upgrade, every new file must exceed the highest previous rate.
- The UI shows Lidarr rates in kHz. A Tidarr Hi-Res label alone cannot establish an exact sample rate or prove audio fidelity.

If Lidarr still shows the old quality, mixed files or missing details, the offer remains available. Retry after import finishes. Music Audit handles audio validation.

### Confirm Matches

**Review → Confirm Matches** shows recording ambiguities with a possible quality gain. A partial edition with a quality gain requires explicit confirmation before it appears in Upgrades. It must match the album or have consistent artist credits and pair at least four tracks covering at least two thirds of the library tracks. Unpaired titles may reflect different names, so compare both lists. When a bonus disc repeats a title as a labeled alternate take, a unique studio track can pair if its duration agrees within three seconds. Ambiguous duplicates remain unpaired.

![Confirm Matches queue with proposed editions and unpaired track warnings](images/confirm.png)

Album details compare your quality and track count with the Tidarr edition. Hi-Res indicates a possible 24-bit upgrade. Standard lossless alone does not confirm 24-bit audio.

In this offline example, the Hi-Res edition pairs with three of four library tracks. Expand **Compare tracks** to identify the missing track before choosing an action.

![Album review showing four library tracks, three paired tracks and the choices to accept, reject or defer the edition](images/partial-edition-review.png)

- **Use Tidarr Edition** confirms the match even if the edition lacks bonus tracks. Check the missing tracks first. Quality eligibility is independent and files stay untouched.
- **Keep Mine & Defer** clears the current review and schedules a new check in 30–60 days. Album details show the date.
- **Wrong Match** rejects the recording. Open the album in Library to undo the rejection.

Changed evidence can invalidate previous choices.

### Request on Tidal

Find Missing Albums displays the Lidarr year in parentheses when available. **Missing from Tidarr** lists complete negative searches. **Request on Tidal** on Find Missing Albums and album pages opens Airtable in a new tab with artist, album, content type, territory and release year when available. Opening it preserves your queue position and does not submit or record a request. Submit requests directly on Airtable. Previous request dates remain visible in Request history on the album page.

Eligible albums return to routine discovery automatically. You do not need to start a watch or submit a request to keep checking.

### Discovery status

The homepage includes completed manual matches and manual no-match decisions in the checked total and shows their count in parentheses. Each album counts once. Stale results return to pending, and failed checks remain separate.

When Tidarr marks tracks unavailable or unready to stream, album details list the affected titles. Even a full title match cannot qualify that edition for an upgrade while those tracks are unavailable. Settings shows provider usage and delays. The default limits are cumulative across restarts. Pause and resume never replenish them. Only enable the optional `--rolling-24h` flag with separately approved recurring allowances. Only Tidarr has a request budget. Lidarr counts are informational. Existing charges carry over conservatively. Cached evidence can keep the interface useful while work is paused. Use the portal controls instead of an external writer against live SQLite.

![Settings showing the Dark theme, paused discovery and the rolling Tidarr request budget](images/settings.png)

## Build and start

Use the existing locked Python environment for tests. From a clean repository revision run the commands below. The ordinary Dockerfile still targets the legacy coordinator.

```sh
scripts/check.sh
python3 scripts/check-docs.py
docker build -f Dockerfile.v2 -t "music-upgrader-v2:$(git rev-parse --short=12 HEAD)" .
```

Copy the [v2 stack example](v2.portainer.yaml) into private deployment configuration. Select the tested image, create a new private state directory owned by the container user and mount owner-readable admin password hash and session secret files. Use the effective password hash, including any existing override. Require at least 32 characters for the session secret. The [bootstrap instructions](deployment.md#prepare-state-and-credentials) describe secret creation. Keep provider keys out of arguments. Use trusted private access. Set the bind address and trusted host together, and enable --secure-cookie behind HTTPS. Never expose plain HTTP to the public internet.

The default entry point is python -m music_upgrader.v2_runtime. It opens /state/discovery.sqlite on local storage in WAL mode and takes an exclusive process lock. Keep the database and its sidecars together. Use SQLite backup or stop the application and verify a complete checkpoint before copying a single file. Never run the database over a network share. It replays missing decision versions before serving the library. Health checks use /healthz and /readyz. Sign in at `/login`. Sessions expire 12 hours after sign-in or when the process restarts. Activity does not extend the session. The separate [offline preview](offline-benchmark.md) stays local and unauthenticated.

## Enable read-only discovery

The template starts with live access disabled. When authorized, add --enable-sync, --lidarr-url, --tidarr-url, --lidarr-api-key-file, optional --tidarr-api-key-file and a positive --tidarr-limit. For a shared 1,500-read rolling budget with 100 reserved for manual comparisons, use `--rolling-24h --tidarr-limit 1500 --manual-reserve 100`. Automatic work, including scheduled checks of confirmed matches, can use at most 1,400 reads. Manual previews can use any remaining capacity within 1,500. Both obey spacing, batch waits and cooldowns. Existing reads retain their expiry and count toward background usage if unclassified. The reserve defaults to zero. The legacy --lidarr-limit argument is accepted and ignored. Mount protected key files read-only. Use origins without paths or credentials. The default territory is US. Optional --tidarr-edition and --tidarr-search accept trusted browser URL templates containing {id} and {query} respectively. Confirm the actual route before enabling links.

A new queue starts paused. Use Settings to resume or pause, see last sync and compare counts with limits. The default Tidarr budget counts **cumulative attempts per database**, including failed attempts, and persists through restarts. Resume does not grant a new budget. In cumulative mode only, an exhausted allowance requires a separately approved increase to the configured total. In rolling mode, capacity returns as individual charges age out. An ordinary batch wait ends automatically. Lower or unchanged exhausted limits do not replenish the queue. Changing configuration does not clear an existing resume decision. For a quiet maintenance boot omit --enable-sync.

### Scheduling and retries

One worker checks Lidarr inventory every six hours and queues albums with files. A new installation can queue the entire collection. Start with a bounded allowance. V1 imports without a V2 job result enter the queue immediately, subject to holds and throttling. Verified ceiling albums wait for an inventory change. Missing file statistics alone do not prove removal. Changed albums and routine rechecks share the queue.

Each meaningful automatic or manual comparison gets an independently randomized 30–60 day deadline saved in SQLite. This includes completed negative searches and usable partial editions. The first rollout staggers existing V2 results once from their original check time. At startup, V2 retires active watches and keeps each album’s routine discovery deadline and request history.

Technical failures without a usable comparison retry after one hour, then daily from the third consecutive failure at the same step. A failure at a different step starts a new count. The importer preserves the discovery cadence, historical watch preferences, provider cooldown and per-album retry dates. Settings shows the effective limits when sync is enabled.

Projected library evidence is cached for 15 minutes, catalog data for one hour. Calls are serialized. Lidarr reads run sequentially without a fixed delay or quota. During Tidarr waits, due library work is prepared and saved for later catalog checks. Changes to library fingerprints invalidate prepared data. Tidarr spacing and batch waits persist across restarts. A verified all-24-bit FLAC album skips Tidarr. A missing or inconsistent baseline needs Lidarr reconciliation.

A search is bounded at 50 pages and 20 detailed editions, with up to 2,000 tracks per edition. Partial results stay inconclusive. Tidarr cooldowns apply only to catalog checks. Lidarr failures retain their own retry delay. Authentication failures pause discovery. Inspect the key or Tidarr session before resuming. No download is initiated from this portal.

## Transfer and switch

1. Keep the legacy database separate. Freeze v1 writes and create a consistent SQLite backup with no sidecars. Save the old manifest, protected configuration and image. Check active downloads, imports, staged files and cleanup first. Leave external services untouched.
2. Start with a closed populated v2 inventory copy using the same territory. Use a trusted operator environment and detached copies. The migration tool accepts v1 schema 17 only and runs without provider access. This tool is intentionally outside the runtime image.

```sh
PYTHONPATH=src python3 scripts/rehearse-migration.py --detached-v1 inbox/v1.sqlite --detached-v2 inbox/v2.sqlite --territory US
```

3. Resolve all reported blockers. Confirm mapped albums, source request counts, confirmations, watch history, cooldowns and unresolved holds. Keep-current decisions apply to the reconciled evidence snapshot. Changed evidence can reopen a recommendation. The migration report separates prior decisions from those that still apply. Old no-match and no-lossless decisions require fresh checks. Pending work is never copied into discovery jobs. The source remains the historical archive.
4. Repeat with --output inbox/reconciled.sqlite to create a new file without overwriting an existing one. Verify the report and restore a backup in isolation. Keep secrets and data out of Git.
5. With cutover approval, stop v1 scheduling, reconcile the final delta from frozen inputs, and bind v2 to the private portal address. Start with sync disabled. Verify login, counts, request history and handoff. Enable one scheduler under the agreed limits. Confirm a bounded cycle and restart. Avoid new decisions during this short check so rollback remains straightforward.
6. If checks fail, stop v2 first and preserve its database and later request deadlines. Reconcile later decisions, request charges and cooldowns manually before allowing v1 scheduling again. Restore the paired v1 image, manifest and backup. There is no automatic reverse migration.
7. When the checks pass, retire only the inventoried v1 resources authorized for removal. Keep the verified offline recovery archive. Do not remove shared services, credentials, staged content or media. No fixed soak interval is required.

## Manual Match

Open an active album and expand **Manual Match**. Paste a Tidal album link (with or without an artist slug), an album link from your configured Tidarr instance, or a numeric ID. Select **Submit match**. You can move on immediately. The Library shows **Comparison Pending** while the worker checks the edition under the usual Tidarr limits. Clear matches are pinned automatically, including editions with extra tracks. Quality is assessed separately. Only eligible improvements appear in Upgrades. Nothing downloads.

Open **Review** for exceptions such as missing tracks, conflicting recordings or credits, unavailable editions, uncertain quality or failed lookups. On the album page, choose **Refresh comparison** to check a queued lookup, **Retry comparison** after a failure or **Cancel comparison** to discard a pending preview. Check the warnings before selecting **Use Tidarr Edition**. Missing tracks may leave gaps. **No match found** records your finding until the next automatic comparison and leaves routine discovery enabled. **Undo · Return to automatic** clears the manual decision and queues routine discovery. On the ordinary album form, **Leave automatic** exits without recording a negative finding. In a manual follow-up it dismisses the outstanding review.

![Manual Comparisons with a failed lookup and a Retry comparison link](images/manual.png)

## Guided matching

**Review** has three panels. **Confirm Matches** covers proposed upgrades. **Find Missing Albums** opens one album at a time. **Manual Comparisons** collects comparison exceptions and outstanding manual follow-ups.

The missing queue requires a completed V2 search with no match, tied to the current inventory job and latest snapshot. Imported results, incomplete checks and pending previews stay out.
- **Submit Match & Next** queues a comparison and advances immediately. Check Manual Comparisons for exceptions.
- **No Match Found & Next** records a completed manual search and keeps routine checks enabled. Unchanged evidence will not reopen the same task.
- **Skip** defers the album for 30–60 days without recording a negative finding.

![Find Missing Albums showing the album, match input and options to submit, record no match or skip](images/matching.png)

Give a browser agent with access to the portal and Tidarr the link from **Open guided matching for an agent** at `/review/missing?agent=1`. The instructions stay open as it advances. A suggested prompt follows.

> Work through one pass using the matching guide on this page. Submit strong matches for automatic completion. Skip uncertain ones. Stop at the end of the pass or on an access or rate-limit error. Report submitted, unmatched and skipped counts.

This is a guided browser workflow. It grants no new access. Upgrader queues submitted comparisons under its existing limits. Searches made directly in Tidarr are outside Upgrader’s request counter.
