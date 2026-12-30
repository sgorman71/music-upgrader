# Music Upgrader

For the discovery-only service use the [v2 runtime and cutover guide](docs/v2-service.md). Build with Dockerfile.v2. Password protection defaults to on. Only use `--no-password` on a trusted private network. The default Dockerfile and following coordinator instructions still describe v1.

Start with **Upgrades** for better catalog editions and **Review** for recordings that need a decision. Use **Review → Find Missing Albums** to match missing releases. Album pages retain previous request dates. Library holds all saved assessments. The discovery summary shows coverage and provider limits. See the [workflow guide](docs/v2-service.md#daily-use).

For one-at-a-time matching, open **Review → Find Missing Albums**. The [guided matching workflow](docs/v2-service.md#guided-matching) includes a link format and a short handoff prompt for a browser agent.

## Legacy coordinator

Music Upgrader helps a single library administrator find potential audio upgrades, download selected editions through an existing Tidarr instance, and review measured results before importing through Lidarr. Python, SQLite and a server-rendered web interface track work across restarts; an HTTP CLI uses the same authenticated API.

Automatic edition matching, candidate discovery and periodic catalog rechecks prepare upgrade plans. Downloads and imports require explicit actions.

## Offline discovery experiment

The v2 experiment imports a private, sanitized archive into a separate SQLite evidence store and replays decisions offline. The local watchlist and portal run on a disposable database copy. No live providers or background jobs run. See [Offline benchmark](docs/offline-benchmark.md) for inputs, replay instructions and limitations.

## Documentation

| Guide | Contents |
| --- | --- |
| [Architecture](docs/architecture.md) | Components, data flow, state and quality policy |
| [Configuration](docs/configuration.md) | Server flags, credentials, mounts and CLI |
| [Deployment](docs/deployment.md) | Portable Docker deployment, permissions and verification |
| [Operations](docs/operations.md) | Backup, migrations, rollback and maintenance |
| [Troubleshooting](docs/troubleshooting.md) | Matching, imports, cleanup and recovery |
| [Tidarr hi-res fix](docs/tidarr-hires-fix.md) | Pinned upstream authentication patch and maintenance |

## Prerequisites

- Python 3.11 or later; the development and container runtime is pinned to Python 3.15.3.
- Git and permission to install the hash-locked packages in `requirements.lock`.
- FFmpeg on `PATH` for complete audio/decode verification. The container image pins FFmpeg in [Dockerfile](Dockerfile).
- Optional Node.js for local JavaScript behavior tests; it is not a runtime or frontend-build requirement. Those tests skip when Node is absent.
- For real operation: reachable existing Lidarr and Tidarr, a valid Tidal session in Tidarr, and the configured staging mounts.

No `.env` file is used. Configuration uses command-line flags and protected credential files.

## Local setup

Clone the repository and install the locked dependencies:

```bash
git clone https://github.com/sgorman71/music-upgrader-public.git
cd music-upgrader-public
```

The direct application dependencies are Flask 3.1.3, Waitress 3.0.2 and Mutagen 1.48.1. [requirements.lock](requirements.lock) pins their complete transitive dependency set and artifact hashes; install that lock rather than only the direct packages.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.lock
scripts/check.sh
.venv/bin/python scripts/check-docs.py
.venv/bin/python scripts/smoke-test.py
.venv/bin/python scripts/metadata-smoke-test.py
```

`check.sh` runs unittest, Python compilation and build-pin validation; there is no separate configured linter/typechecker. Both smoke tests use temporary loopback servers and synthetic data, not real services or acquisitions. Decoder-dependent checks skip without FFmpeg; JavaScript checks skip without Node. CI uses the pinned Python image and runs `check.sh`, without image publication.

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

Open [the local interface](http://127.0.0.1:8787). Without metadata configuration, Library explains that the connection is unavailable. Follow [Configuration](docs/configuration.md) to enable sources. HTTP is intended for the trusted LAN only; it does not encrypt credentials or metadata.

## Use the application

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

Ordinary browser use requires no run IDs or JSON. Catalog hi-res labels indicate potential; they do not prove the resolution delivered. See [quality and state rules](docs/architecture.md).

## Developer entry points

```bash
PYTHONPATH=src .venv/bin/python -m music_upgrader --help
PYTHONPATH=src .venv/bin/python -m music_upgrader.cli --help
PYTHONPATH=src .venv/bin/python -m music_upgrader.cli \
  --url http://127.0.0.1:8787 \
  --token-file /protected/path/cli-token plan-list
```

Follow [Deployment](docs/deployment.md) for a container installation. Documentation-only changes do not require redeployment. Site-specific settings belong outside this repository.

Change the admin password under **Settings → Accounts** while signed in. Saving signs out all browser sessions; the new password survives restarts. See [password configuration and recovery](docs/configuration.md#change-the-admin-password).

See [Configuration](docs/configuration.md#background-catalog-schedule-and-status) for discovery scheduling and cooldowns.

**System health** updates saved metrics every 30 seconds with JavaScript. Updates pause in hidden tabs and while you inspect details or select text. Use **Refresh** to update on demand. Other pages update through explicit actions or manual refresh; use **Refresh progress** on plan details to see matching, download and import updates.

Status charts share a consistent plot area and align bars and observations to time-bucket centers. Missing observations stay blank, without coverage shading. Historical definition changes remain marked.

Settings contains **Tidal Discovery**, **Configuration**, and **Accounts**. The Status backlog chart counts albums without a recorded discovery check; complete manual edition comparisons update discovery history and the backlog using their original observation dates. Reopening cached evidence does not make it fresh.

Manual Tidal album comparisons are recorded separately from HTTP request counts. Complete mismatched or lossy editions still establish a successful lookup, without making them eligible for download. Saved plan evidence is reconciled with historical provenance; existing graph snapshots are preserved.

Edition matching searches up to ten pages and compares up to six plausible editions. A truncated search requires review. **Matching details** separates album identity, original track coverage, additional tracks and catalog quality. Search labels help locate candidates. Normalized track titles, minor spelling differences, remaster tags and unique track alignment across disc or sequence changes determine coverage. Duration supports a comparison but never rules out a match by itself. Explicit/clean differences and streaming availability remain warnings.

An identified album can still have no eligible upgrade. HIGH and LOW are lossy. A generic LOSSLESS label cannot establish an improvement over existing lossless files. The downloaded files must pass measured verification. Older scans retain their saved evidence until rechecked.

For an expanded release, keep the complete track list. Every original needs a unique counterpart. Each replacement must improve on its mapped library file, and each extra track must independently pass decoding and lossless stereo checks. Review the full target release in Lidarr before approving a switch. Missing or ambiguous target releases leave the staged files in place. Partial import is unavailable for a changed track layout.
