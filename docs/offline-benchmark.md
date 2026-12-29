# Offline matching and discovery

Use a sanitized benchmark ZIP with its original scorecard. Keep the ZIP and results private. Run from the repository root in the project's existing Python environment.

```sh
PYTHONPATH=src python3 scripts/benchmark-discovery.py inbox/sanitized-benchmark.zip inbox/replay
```

The runner blocks Python socket operations and reads members directly from the archive. It verifies the baseline matcher and the manifest checksums for library, discovery and paired snapshots. It also compares v1 identity and alignment counts for every pair against the saved scorecard. The input hash in summary.json identifies the entire ZIP, including the prior calibration sample.

- **matching.csv** compares one library album and one catalog edition at a time. Direct snapshots take priority over prior calibration pairs. Additional comparisons join saved references to archived tracks by catalog ID. Joined observations may differ in date. The forced comparison can inspect excluded albums. The latest pair check re-evaluates directly paired editions against the inventory in the export. A missing discovery track list can use historical associations only when they still satisfy the current file ID and coverage checks. Pair checks do not establish a complete search or authorize a download.
- **discovery.csv** applies the library screen before matching. It uses current archived file records with saved track associations. The runner requires an explicit completed search and all reported candidate IDs before treating a list as complete. A saved summary does not establish track correspondence. Neither a missing list nor an inconclusive result establishes catalog absence.
- **summary.json** reports counts, not accuracy. Prior calibration, hand-selected edition reviews and cross-date joins are development evidence. Measure precision and recall separately on independently labeled data.

The pure engine in [offline_discovery.py](../src/music_upgrader/offline_discovery.py) separates library eligibility, candidate scoring, album identity, track compatibility and catalog quality. Use eligibility before obtaining candidates. A caller can pass a lazy iterable to discover. Use compare for an isolated pair, even for a library album already at the ceiling. The isolated v2 portal uses these decisions. Production v1 workers do not import this module.

## Isolated discovery store

Use a trusted, sanitized single-territory archive and a local directory restricted to the owner. Run from the v2 worktree. Choose the territory of the archived evidence. Do not point these commands at the live coordinator, a mounted service directory or the v1 workflow database.

```sh
mkdir -p inbox
export PYTHONPATH=src
python3 scripts/offline-discovery.py --db inbox/evidence.sqlite load inbox/sanitized-benchmark.zip --territory US
python3 scripts/offline-discovery.py --db inbox/evidence.sqlite replay
python3 scripts/offline-discovery.py --db inbox/evidence.sqlite index --limit 20
```

For the next page, pass the last returned cursor as the value of `--after`. Use `--album-id` with a Lidarr ID to see all its observations. To examine one record, replace the example snapshot ID with one returned by the index.

```sh
python3 scripts/offline-discovery.py --db inbox/evidence.sqlite inspect SNAPSHOT_ID
```

These commands run locally with Python socket events blocked. The store checks the v2 SQLite application identifier before accepting an existing database. The archive and database contain private listening metadata. Keep both outside Git and out of logs. Inspection prints one album's evidence, including track lists.

### Hi-Res catalog evidence

For fresh detached US observations, parse each search result and album detail with
`tidal_summary(raw, "US", include_quality_tags=True)` and each track with
`track(raw, "tidal", include_quality_tags=True)`. Attach the validated complete track
list to the detail and combine the two observations with
`offline_archive.with_detail(summary, detail)` before ingesting. These parsers
consume supplied metadata. They make no requests. The default v1 calls are unchanged.

The saved `catalog_quality` is the original `audioQuality`. The separate
`quality_tags` list contains sorted, distinct `mediaMetadata.tags` values.
`search_quality` preserves the search evidence. Album detail and tracks retain
their own tags, audio modes and availability. The decision's `catalog_tier`
maps the exact `HIRES_LOSSLESS` tag to `HI_RES_LOSSLESS` even when
`audioQuality` says `LOSSLESS`. A complete, consistent stereo edition can
indicate a potential upgrade. Mixed track tiers, missing tags for a fresh
lossless observation, unavailable tracks or conflicting evidence require review.
Catalog metadata cannot establish the delivered bit depth or sample rate.

Older archives lack the tag field. Legacy `HI_RES_LOSSLESS` labels remain usable.
For comparison with prior runs, a legacy standard-resolution match with only
`LOSSLESS` keeps its historical `no_upgrade` status. The reason
`hires_unverified` and portal label “Matched · Hi-Res unverified” distinguish
these from checked standard editions. A fresh catalog observation is needed
before concluding that Hi-Res is absent.

### Replay contract

- A trailing `(Bonus Track)` on either track title can pair an otherwise unique song. Original titles and extra tracks remain intact. Recording differences such as live versions or unreleased takes still require review for a potential upgrade.

- An archive import is a single transaction. Duplicate inventory or discovery album IDs, an unknown inventory reference or a conflicting catalog territory cause the batch to fail. The database can be reused after rollback.
- Each observation includes the library file evidence, territory, available timestamps, reported search completion, effective list completion and ordered candidate references. Quality-only references have no search rank. A catalog track list may come from an earlier review or calibration. The evidence source and available dates remain attached. Older evidence cannot prove present availability.
- At the quality ceiling, on an unavailable album or with unknown library coverage, the pipeline records a skipped search and never iterates the candidate generator. Retain the original archive for a future import if eligibility changes. Replaying a skipped observation cannot invent a negative search.
- Eligible albums retain candidates below the title threshold as well as evaluated candidates. Inspection shows the original order separately from the decision rank. Each alignment entry contains the zero-based library track index, catalog track index and a variant flag. A null index means the other track was unpaired.
- Matched albums rank ahead of uncertain or conflicting candidates. Among matches, recommendations come first, followed by editions needing review and then editions with no quality improvement. Track coverage, candidate score and edition ID break ties. The first edition can retain recording warnings even when it offers no upgrade. Incomplete evidence still blocks recommendations.
- A self-titled alias can bring a same-artist candidate into comparison. Without a track list it remains unverified. A single overlapping song from an unrelated artist or a separately titled single cannot establish an album match.
- Demo labels retain the recording type when release annotations differ. Repeated songs can be paired on separate discs when the surrounding track layout agrees. These inferred pairings require recording review before an upgrade. Collaborative credits can support identity with a complete track match, while credit discrepancies still require review for a potential upgrade.
- A missing title stays visible as missing metadata. When that candidate cannot reach the screening threshold even with a perfect title, an otherwise established match with no quality gain can be displayed with `evidence_complete=false`. Missing metadata still blocks recommendations and definitive absence.
- For equal track layouts, at least four exact anchors covering two thirds of the tracks can support a narrow spelling correction (terminal “ie” and “y”) or distinguish a reprise from a repeated title. Close durations support these extra pairings only. A timing difference never vetoes a normal title match. Inferred pairs require review before recommending any upgrade.
- A complete search can show a fully paired match with no upgrade even when an alternative lacks a track list. The alternative must have an available catalog summary with a known quality label and a positive track count. Its count must be too small to cover the originals or its quality must rule out improvement. Incomplete or conflicting data still blocks a definitive outcome. The portal discloses excluded alternatives and the stored evidence remains incomplete. This exception cannot produce an upgrade or a negative search result.
- Unchanged evidence and rules reuse the existing decision. Changed evidence creates a separate snapshot. A fingerprint of the engine, matching, policy and storage source files versions decisions. Running replay after a change adds decisions without overwriting old ones. Pass the previous version string using `inspect SNAPSHOT_ID --version VERSION` for a historical result.
- Replay processes all stored snapshots, including historical ones. Its totals count observations. Load totals describe that input batch. Neither operation starts a scheduler or contacts Lidarr or Tidarr.

Storage preserves what the archive contains. A completed historical search with an abbreviated list is still incomplete for replay. This offline experiment does not reconstruct missing candidates, refresh the catalog or submit watchlist requests.

## Local discovery portal

Use the existing Python environment with the locked dependencies. Stop writers before copying a closed v2 evidence database. Choose a new private destination. Keep this working copy for watch history and never replace it with a fresh export.

```sh
umask 077
cp -n ../inbox/phase-three/evidence.sqlite ../inbox/phase-four-portal.sqlite
PYTHONPATH=src python3 scripts/offline-portal.py --db ../inbox/phase-four-portal.sqlite
```

Open http://127.0.0.1:8794 on your own computer. Stop with Ctrl+C. The preview binds to loopback, blocks outbound connections and accepts only local host names. Use it on a trusted single-user machine. Do not expose it through a proxy.

- Upgrades shows potential improvements from catalog labels. Library shows the latest decision in each territory. Review track pairings and version warnings on an album page.
- Watch an album without submitting anything. After a completed unsuccessful search you may separately confirm an external request. Stopping a watch retains its history.
- To update saved evidence, stop the preview, load another approved sanitized archive into the working copy using the offline loader and restart. Startup reconciles watches. New availability appears once even if quality stays the same. A seven-day interval and shared cooldown determine due work offline. No timer contacts a provider. The 24-bit ceiling pauses checks.
- Settings stores the appearance preference in a local browser cookie. Optional startup flags `--tidarr-edition` and `--tidarr-search` take trusted HTTP(S) URL templates containing `{id}` or `{query}`. Configure only supported routes without credentials. The edition link takes precedence. Following a configured link leaves the preview and may initiate a lookup. Leave both flags unset for offline work.
