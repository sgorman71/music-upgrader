# Operations and maintenance

## V2 release checks

Run the [repository checks](../README.md#development-and-tests) before publishing a revision. Pull requests test the candidate without publishing. A push to `main` can publish a V2 image and advance the production manifest, even when only documentation changed. Check [managed delivery](deployment.md#managed-delivery) before pushing.

For an authorized runtime update, save the image tag, private stack configuration and a recoverable state backup. Follow [V2 deployment](deployment.md#deploy-v2). Verify readiness, login, Library filters and all three Review panels. Compare provider counters, pause state and the next eligible check with the pre-update values. Opening an external service or submitting a match is unnecessary for these checks.

## V2 backup and recovery

- Keep one process per state directory. For a cold backup, stop the service, confirm it has exited and copy the entire private state directory including SQLite sidecars and any password override. Keep credential mounts protected separately.
- For an online database backup use SQLite's backup facility. Copying only the main file while WAL writes are active can lose decisions and request charges.
- Test a restore on an isolated copy with sync disabled. Check SQLite integrity, recent decisions, request history and deadlines. Preserve the original until recovery is verified.
- For rollback, stop the replacement and preserve its state. Restore the matching image and compatible state together. Reconcile newer decisions, charges and cooldowns before allowing discovery to resume. An older backup can undercount recent usage. Keep sync off while accounting is uncertain.

## V2 routine checks

Use **Settings** for provider status and **Library** for individual deadlines. A batch wait can coexist with Lidarr preparation. A manual comparison consumes the same shared allowance and can finish during a later batch. Distinguish completed comparisons from request counts and polling intervals. Review [troubleshooting](troubleshooting.md) before retrying.

## Legacy V1 operations

The remaining sections apply only to the V1 coordinator.

## Release and deployment

Follow [Deployment](deployment.md). Use committed Git SHA image tags; the delivery workflow publishes only V2 images. The package version is not a release identifier. Keep site-specific commands and infrastructure identifiers in separate private environment documentation.

## Backup and migration

Migrations in `migrations/` run transactionally at startup. Current schema is 17; automatic downgrade is not supported. Before an upgrade, finish or reconcile external downloads/imports, stop only the coordinator, and back up its complete state directory and deployment manifest. Include database sidecars, candidate-storage artifacts, settings.json and the password override when present. Preserve credentials separately with restricted access. Do not copy a live SQLite database over a network share; a SQLite native backup covers the database but does not replace artifact/configuration backup.

Start the new image and verify login, read-only pages, preserved plans/history and scheduling state. From the running container, check:

```bash
docker compose -f /protected/path/compose.yaml exec coordinator python -c "import sqlite3; db=sqlite3.connect('file:/state/workflow.sqlite?mode=ro', uri=True); print(db.execute('PRAGMA integrity_check').fetchone()[0]); print(db.execute('PRAGMA user_version').fetchone()[0])"
```

Expect `ok` and schema `17` for this source version. Startup must retain catalog deadlines/cooldowns and unexpired browser sessions. Schema 17 adds the Tidal watchlist and preserves existing request history. Back up stopped schema-16 state before this upgrade; rollback requires the previous image and its matching pre-upgrade state, not an image-only downgrade. Do not initiate downloads, imports or catalog probes as deployment checks.

## Rollback

Keep the previous image, manifest and matching pre-upgrade state. Stop the coordinator and restore these together. Never open a newer-schema database with an older image. Restoring older protected state can also restore its older password and connection settings.

## Portal checks after an approved update

Check the Upgrades queue, saved search, active plans, watchlist, History and System health with an existing session. Compare decision and review counts with saved records. The browser theme defaults to Dark unless a preference exists. Do not start a catalog check, download or import to test navigation. A complete transfer alone does not mean the audio passed verification.

The coordinator prepares one full saved-scan view at a time. Other scan requests may briefly queue while it loads the evidence and encodes each album. The API still returns all matching albums in one JSON response. For large-library checks, read the response in chunks and measure the container's peak memory and restart count. Run any client that decodes the entire response outside the coordinator's memory limit.

Before releasing changes to scan handling, exercise concurrent read-only requests against an isolated copy of representative data under the target memory limit. Include Upgrades, System health, Candidates and the full scans API. Confirm the response contents and check for out-of-memory events even if the container reports healthy afterward.

## Maintenance

- Keep requirements.lock aligned with pyproject.toml and preserve dependency hashes and Docker build pins. Run `scripts/check.sh`, `python3 scripts/check-docs.py` and both README smoke checks. No separate linter/typechecker is configured.
- Keep secrets, runtime state, audio and rendered deployment manifests out of Git and build contexts.
- Retain uncertain import evidence and manually preserved audio. Scoped cleanup is tied to explicit accept/reject decisions; do not purge shared staging indiscriminately.
- Preserve scheduling state and bounded request history during upgrades. Status reads should not trigger catalog traffic.
- See [Tidarr patch maintenance](tidarr-hires-fix.md) before changing a patched Tidarr image.

## Private environment records

Keep infrastructure addresses, host paths, deployment receipts and personal operational notes in a separate private repository. Store actual credentials outside Git. GitHub has no private-directory permission inside a public repository. Review commits and examples for personal details before publication.

## V1 operator walkthrough

Use the [development environment](../README.md#development-and-tests) for these legacy commands.

Create owner-only local credentials outside Git and start a metadata-unconfigured development instance:

```bash
.venv/bin/python scripts/provision-local-secrets.py /tmp/music-upgrader-secrets
mkdir -p /tmp/music-upgrader-runtime
chmod 700 /tmp/music-upgrader-runtime
PYTHONPATH=src .venv/bin/python -m music_upgrader \
  --database /tmp/music-upgrader-runtime/workflow.sqlite \
  --admin-password-hash-file /tmp/music-upgrader-secrets/admin-password-hash \
  --cli-token-file /tmp/music-upgrader-secrets/cli-token \
  --session-secret-file /tmp/music-upgrader-secrets/session-secret
```

Open [the local interface](http://127.0.0.1:8787). Without metadata configuration, Library explains that the connection is unavailable. Follow [Configuration](configuration.md) to enable sources. HTTP is intended for the trusted LAN only; it does not encrypt credentials or metadata.

### Use the V1 application

1. Open [the configured interface](http://127.0.0.1:8787/) and sign in. **Upgrades** highlights the next decision. Uncertain external work comes first, followed by import reviews, edition choices and potential upgrades. Open **Find an album** (Command/Ctrl+K) to search the saved inventory without contacting either provider. Choose **Browse library** for the artist picker and live source refresh.
2. Use **Browse library**. Artists appear A–Z. Albums appear oldest year first, with unknown years last and titles breaking year ties. Choose an artist, check albums, add them to the selection, and create a plan. **Test run** requires exactly one album.
3. Open **All albums** on Upgrades for detailed results at `/candidates`. **System health** separates **Lidarr metadata freshness** from **Tidal catalog lookups**, schedule health, history and rate limits. Lidarr inventory and bulk file metadata refresh independently on a five-minute target, including during Tidal cooldowns. The direct Candidates link defaults to **Likely upgrades**. **Needs your choice** contains actual edition choices; **Organize backlog** groups saved results for bulk resolution, and separate views show waiting and resolved albums. Use table filters and sorting, select albums, and choose **Review selection**. Review every checked album, including any hidden by filters, before creating a plan or opening a resolution preview. Without JavaScript or tab storage, selections apply to the current page only. No scan-start or resume action is needed.
   To clear a large review backlog, choose **Organize backlog**. The preview separates **Keep current files — no proven upgrade**, **No matching Tidal edition found**, waiting system work and genuine choices. Inspect saved evidence inline, uncheck exceptions, then apply the recommended resolutions to the selected albums. **Keep current files** can also record your own decision. **Undo** reverses a batch where its evidence/decision is still current. No plan, catalog request, download or import is started by organizing, resolving or undoing backlog items.
   Resolved albums remain eligible for normal scheduled Tidal lookups. Repeated unchanged findings and timestamp-only updates stay resolved; meaningful changes to plausible editions, quality, library files, country or upgrade rules reopen the item. Temporary lookup errors do not undo a prior resolution. There is no permanent-exclusion action. Resolved decisions and their evidence remain visible under **Resolved**; use **Create plan from selected albums** only for upgrades you choose to pursue.
4. Wait for automatic edition matching. Clear matches are selected; ambiguous editions or incomplete identity/track evidence require **Choose Tidal edition**. Compare tracks and confirm intent. If a saved selection remains blocked, the plan shows its current review issues and links directly to **Review blocking details**. Missing MP3 or AAC bit depth alone does not block edition confirmation; sample rate and channel information are still required. Explicit/clean differences and false or unknown catalog streaming-availability flags are warnings: review their affected tracks before confirming or starting downloads. They do not block otherwise valid matching or download attempts. Each imported track must pass measured-audio verification; a partial upgrade can preserve the existing files for missing or failed tracks. Previously blocked selections require **Refresh comparison** and confirmation again; historical decisions are retained. An intentional different release remains review-required.
   If no edition matches, choose **No match found? Request a Tidal add**. Review the Lidarr artist, album, year and available monitored-release label; unavailable details remain blank. Open the prefilled external form, submit it, then choose **I submitted the request** in Music Upgrader. The plan records **Match not found, Tidal Add requested** and the submitted metadata. Candidates shows **Missing from Tidal — requested** with the request date while a request remains pending in an active plan. Plans separates **Active** from **Pending Tidal Requests**. Plans waiting entirely on requests appear only in Pending; mixed plans also remain Active. Use **Pending Tidal Requests** on Plans to revisit these albums and compare a later match. This does not authorize downloads.
5. Editions explicitly labeled HIGH or LOW (including individual tracks) show **Lossless unavailable for this edition** and cannot be downloaded. The comparison explains this as **No Tidal Lossless Version Available for This Edition**. HIGH/LOW are lossy catalog tiers; they do not indicate a lossless option. Choose another edition. Unrecognized catalog quality shows **Lossless availability unknown**; delivered-file verification remains required. Choose **Start downloads**. Matching must finish first. Existing Tidarr downloads sequentially using MAX stereo, without Atmos. **Start remaining** queues only unattempted albums. Progress includes every selected album, including **Not started** entries.
6. Compare existing library properties with measured downloaded files. **Accept import** disables immediately and shows **Submitting…**, then displays import progress. It submits only verified eligible files to Lidarr in copy mode. If Lidarr cannot identify the tracks, use **Review track mapping**, assign each file to its library track, and choose **Accept reviewed import**. **Import N verified upgrades** allows a partial upgrade when some tracks are missing or fail verification; only eligible, unchanged files are submitted, and other library tracks stay as they are. The report lists every expected track and names missing tracks. **Keep staged files for later** records your choice without deleting or importing anything. **Retry missing tracks** creates a separate, explicitly authorized track-only attempt and preserves earlier files; unavailable tracks may still fail. It does not retry failed files already in staging. Use **Review rejection and cleanup** to inspect the staged filenames and confirm the named album before rejecting it. Leaving the page does not record a decision. Accepted partial imports clean up only files confirmed imported; other staged files are retained.
7. Edit unstarted work, abandon unfinished plans or archive completed duplicates. History shows completed outcomes and archived work. Open **Details → Hide from history** to remove a row from view while retaining operational evidence. Abandoned unfinished work stays out of History. New visits default to Dark. **Appearance** retains existing System, Light and Dark choices in this browser.

Ordinary browser use requires no run IDs or JSON. Catalog hi-res labels indicate potential; they do not prove the resolution delivered. See [quality and state rules](architecture.md).

### V1 developer entry points

```bash
PYTHONPATH=src .venv/bin/python -m music_upgrader --help
PYTHONPATH=src .venv/bin/python -m music_upgrader.cli --help
PYTHONPATH=src .venv/bin/python -m music_upgrader.cli \
  --url http://127.0.0.1:8787 \
  --token-file /protected/path/cli-token plan-list
```

Follow [Deployment](deployment.md) for a container installation. V1 needs no manual redeployment for documentation changes. The [V2 delivery workflow](deployment.md#managed-delivery) still runs. Site-specific settings belong outside this repository.

Change the admin password under **Settings → Accounts** while signed in. Saving signs out all browser sessions; the new password survives restarts. See [password configuration and recovery](configuration.md#change-the-admin-password).

See [Configuration](configuration.md#background-catalog-schedule-and-status) for discovery scheduling and cooldowns.

**System health** updates saved metrics every 30 seconds with JavaScript. Updates pause in hidden tabs and while you inspect details or select text. Use **Refresh** to update on demand. Other pages update through explicit actions or manual refresh; use **Refresh progress** on plan details to see matching, download and import updates.

Status charts share a consistent plot area and align bars and observations to time-bucket centers. Missing observations stay blank, without coverage shading. Historical definition changes remain marked.

Settings contains **Discovery**, **Watchlist**, **Connections** and **Accounts**. The Status backlog chart counts albums without a recorded discovery check; complete manual edition comparisons update discovery history and the backlog using their original observation dates. Reopening cached evidence does not make it fresh.

Manual Tidal album comparisons are recorded separately from HTTP request counts. Complete mismatched or lossy editions still establish a successful lookup, without making them eligible for download. Saved plan evidence is reconciled with historical provenance; existing graph snapshots are preserved.

Edition matching searches up to ten pages and compares up to six plausible editions. A truncated search requires review. **Matching details** separates album identity, original track coverage, additional tracks and catalog quality. Search labels help locate candidates. Normalized track titles, minor spelling differences, remaster tags and unique track alignment across disc or sequence changes determine coverage. Duration supports a comparison but never rules out a match by itself. Explicit/clean differences and streaming availability remain warnings.

An identified album can still have no eligible upgrade. HIGH and LOW are lossy. A generic LOSSLESS label cannot establish an improvement over existing lossless files. The downloaded files must pass measured verification. Older scans retain their saved evidence until rechecked.

For an expanded release, keep the complete track list. Every original needs a unique counterpart. Each replacement must improve on its mapped library file, and each extra track must independently pass decoding and lossless stereo checks. Review the full target release in Lidarr before approving a switch. Missing or ambiguous target releases leave the staged files in place. Partial import is unavailable for a changed track layout.
