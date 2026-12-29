# Offline matching and discovery

Use a sanitized benchmark ZIP with its original scorecard. Keep the ZIP and results private. Run from the repository root in the project's existing Python environment.

```sh
PYTHONPATH=src python3 scripts/benchmark-discovery.py inbox/sanitized-benchmark.zip inbox/replay
```

The runner blocks Python socket operations and reads members directly from the archive. It verifies the baseline matcher and the manifest checksums for library, discovery and paired snapshots. It also compares v1 identity and alignment counts for every pair against the saved scorecard. The input hash in summary.json identifies the entire ZIP, including the prior calibration sample.

- **matching.csv** compares one library album and one catalog edition at a time. Direct snapshots take priority over prior calibration pairs. Additional comparisons join saved references to archived tracks by catalog ID. Joined observations may differ in date. The forced comparison can inspect excluded albums. The latest pair check re-evaluates directly paired editions against the inventory in the export. A missing discovery track list can use historical associations only when they still satisfy the current file ID and coverage checks. Pair checks do not establish a complete search or authorize a download.
- **discovery.csv** applies the library screen before matching. It uses current archived file records with saved track associations. The runner requires an explicit completed search and all reported candidate IDs before treating a list as complete. A saved summary does not establish track correspondence. Neither a missing list nor an inconclusive result establishes catalog absence.
- **summary.json** reports counts, not accuracy. Prior calibration, hand-selected edition reviews and cross-date joins are development evidence. Measure precision and recall separately on independently labeled data.

The pure engine in [offline_discovery.py](../src/music_upgrader/offline_discovery.py) separates library eligibility, candidate scoring, album identity, track compatibility and catalog quality. Use eligibility before obtaining candidates. A caller can pass a lazy iterable to discover. Use compare for an isolated pair, even for a library album already at the ceiling. The existing portal and its workers never import this module.
