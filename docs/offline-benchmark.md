# V2 offline matching and discovery

Use this guide to reproduce decisions from saved evidence. For a persistent service with scheduled checks, follow the [V2 deployment guide](deployment.md#deploy-v2). Replay totals count observations, while the portal applies current decisions to the latest eligible records.

Use a sanitized benchmark ZIP with its original scorecard. Keep the ZIP and results private. Run from the repository root in the project's existing Python environment.

Both the benchmark and the store loader read `manifest.json`, `library.jsonl`, `discovery.jsonl`, `pairs.jsonl` and `prior-calibration.jsonl` at the ZIP root. The benchmark also reads `album-pair-scorecard.csv`. Use a fresh output directory for each run because the runner overwrites files with the same names.

```sh
umask 077
replay_dir=$(mktemp -d inbox/replay-XXXXXX) &&
  PYTHONPATH=src python3 scripts/benchmark-discovery.py inbox/sanitized-benchmark.zip "$replay_dir"
```

The runner blocks Python socket operations and reads members directly from the archive. It verifies the baseline matcher and the manifest checksums for library, discovery and paired snapshots. It also compares v1 identity and alignment counts for every pair against the saved scorecard. The input hash in summary.json identifies the entire ZIP, including the prior calibration sample.

- **matching.csv** compares one library album and one catalog edition at a time. Direct snapshots take priority over prior calibration pairs. Additional comparisons join saved references to archived tracks by catalog ID. Joined observations may differ in date. The forced comparison can inspect excluded albums. The latest pair check re-evaluates directly paired editions against the inventory in the export. A missing discovery track list can use historical associations only when they still satisfy the current file ID and coverage checks. Pair checks do not establish a complete search or authorize a download.
- **discovery.csv** applies the library screen before matching. It uses current archived file records with saved track associations. The runner requires an explicit completed search and all reported candidate IDs before treating a list as complete. A saved summary does not establish track correspondence. Neither a missing list nor an inconclusive result establishes catalog absence.
- **summary.json** reports counts, not accuracy. Prior calibration, hand-selected edition reviews and cross-date joins are development evidence. Measure precision and recall separately on independently labeled data.

The pure engine in [offline_discovery.py](../src/music_upgrader/offline_discovery.py) separates library eligibility, candidate scoring, album identity, track compatibility and catalog quality. Use eligibility before obtaining candidates. A caller can pass a lazy iterable to discover. Use compare for an isolated pair, even for a library album already at the ceiling. The V2 service and local preview share these decisions. V1 workers use a separate matcher.

## Isolated discovery store

Use a trusted, sanitized single-territory archive and a local directory restricted to the owner. Run from the repository root. Choose the territory of the archived evidence. Do not point these commands at the live coordinator, a mounted service directory or the v1 workflow database.

```sh
umask 077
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
`LOSSLESS` keeps its historical `no_upgrade` status. The saved reason
`hires_unverified` distinguishes these from checked standard editions. A fresh catalog observation is needed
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

Storage preserves what the archive contains. A completed historical search with an abbreviated list is still incomplete for replay. Replay cannot reconstruct missing candidates or refresh the catalog.

## Local discovery portal

Use the database from [Isolated discovery store](#isolated-discovery-store) after the loader exits. For any other database, use a consistent offline backup first. Create a fresh working directory so a previous preview cannot be overwritten.

```sh
umask 077
preview_dir=$(mktemp -d inbox/preview-XXXXXX) &&
  cp inbox/evidence.sqlite "$preview_dir/preview.sqlite" &&
  PYTHONPATH=src python3 scripts/offline-portal.py --db "$preview_dir/preview.sqlite"
```

Open [the local preview](http://127.0.0.1:8794) on a trusted single-user computer. Stop with Ctrl+C. The preview has no login. Keep it on loopback and do not proxy it.

- Inspect the latest Library results, track pairings and version warnings. Local choices affect the working copy. The preview has no worker to complete queued comparisons.
- The preview process blocks outbound connections. A browser following external links can still contact other services. Leave optional `--tidarr-edition` and `--tidarr-search` templates unset and avoid external links during offline review.
- For a new comparison, load approved evidence, replay it and launch a fresh preview. Never replace production state with a preview copy.
