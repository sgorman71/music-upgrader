# Troubleshooting

## V2 symptoms

| Symptom | What to check |
| --- | --- |
| Portal loads but discovery is idle | Check Settings for a paused queue, authentication failure, batch wait or exhausted budget. A new queue starts paused. The example stack omits live sync. |
| Verification or Lidarr shortcut unavailable | Both require `--enable-sync`. If sync is enabled, check Lidarr backoff and whether the album is still in the library. See [verification](v2-service.md#upgrades-and-verification). |
| Portal asks for sign-in again | Sessions end after 12 hours or a restart. If sign-in fails, retry from the login page. Check the mounted hash, any state-directory override and the trusted browser host. Secure cookies require HTTPS. |
| Comparison Pending | Open the album for the reason. A first check, an incomplete search or a queued manual edition can all appear here. Check Manual Comparisons for follow-up work. |
| Missing from Tidarr but absent from Find Missing Albums | The guided queue needs a completed V2 no-match result against the current inventory. Imported, deferred, already handled or pending records can be absent. Try [Manual Match](v2-service.md#manual-match) on the album. |
| Accepted edition absent from Upgrades | Compare the actual tiers and track availability. Confirming a recording cannot establish a quality gain. A mixed library requires per-track evidence. |
| Lidarr shows FLAC but verification still fails | Check the imported release, track titles, distinct file links, bit depths and sample rates. An accepted edition needs all of its tracks. Wait for Lidarr to finish the import and choose **Retry verification**. For a separate import, check the artist, edition name, version and track order. Multiple matching albums require review in Lidarr. The offer remains saved if verification fails. |
| Incomplete Lidarr coverage or unknown quality | Check track-to-file associations for coverage issues and file metadata for quality issues. Correct the source in Lidarr. A catalog search cannot repair the baseline. |
| Request form opens blank | Check the country selection and dependent fields on Airtable. Verify the artist, title and year before submitting externally. Opening the link leaves the queue unchanged. |
| Next check date has passed | The date marks eligibility. Earlier work, request spacing and provider cooldowns can delay execution. Restarting does not reset the allowance. |

For support, capture the displayed status, time zone, image tag and sanitized counts. Omit credentials, private album exports and full request URLs. See [recovery](operations.md#v2-backup-and-recovery) for state problems.

## Legacy V1 troubleshooting

The remaining sections apply only to the V1 coordinator.

| Symptom | Meaning and next step |
| --- | --- |
| Sign-in required after an update | Unexpired browser sessions normally survive restarts. Sessions expire at their configured deadline; a password change revokes all browser sessions. Sign in again using the current admin credential. |
| Track coverage requires review | Open **Review track mapping** from the attempt. Map each staged file to one track in the current library release, then explicitly accept. Wrong-release track IDs require your choice. If Lidarr has not identified a staged file, open Lidarr to correct its identification, then refresh the review. For an incomplete download, choose **Import N verified upgrades** and review only those selected tracks. Missing or failed tracks keep their existing files. Correct genuine song/release mismatches in Lidarr before continuing. Staged files remain available. |
| Invalid credentials | Use the coordinator admin entry, not Portainer/Tidal credentials. Do not paste passwords into reports or chat. |
| Library unavailable | Configure all three metadata inputs: Lidarr URL/key file and Tidarr URL. Check origins, protected-file permissions and connectivity. |
| Too many results | Start in **Upgrades** for prioritized decisions. Choose **All albums** for advanced filters. |
| Saved search misses an album | Check **System health** for inventory freshness. Use **Browse library** to look up the artist directly. |
| Upgrade results show many albums | Use **Likely upgrades** for clear potential upgrades. **Needs your choice** contains genuine choices. Use **Organize backlog** to preview and resolve no-proven-upgrade and no-match groups in bulk, **Waiting** for system follow-up and **Resolved** for saved decisions. **All results** retains the full picture. The header separates the full library total from checked and queued work. A five-minute Lidarr inventory refresh discovers additions in bulk; metadata checks run sequentially afterward. |
| Metadata source is rate-limited | Check Status for the persisted cooldown and request history. A 429 suspends background requests with adaptive backoff, honoring longer Retry-After values. Pending work resumes under the shared batch schedule; cached browsing remains available. Automatic rechecks honor scheduling and cooldowns. |
| Album identified but no upgrade | Check the quality label and existing files. A lossy edition or an unproven quality increase is distinct from a failed search. Recheck older results to apply track-led matching. |
| Alternate release needs review | Identify the full release in Lidarr and refresh identification. Keep all staged tracks together, including bonuses. If any original is missing, choose another edition. |
| Matching needs intervention | Compare editions manually. Ambiguous versions, track mismatches or incomplete identity/track evidence cannot be automatically confirmed. Explicit/clean and streaming-availability flags are warnings; compare the affected tracks before proceeding. Repeated rechecks do not resolve genuine ambiguity. |
| MP3 shows unknown bit depth | MP3 bit depth is not applicable and does not block matching or confirmation. Sample rate and channel information are still required. Refresh and reconfirm a previously blocked selection. |
| Availability or explicit/clean warning | The edition comparison lists affected tracks and distinguishes unavailable from unknown streaming availability. A download attempt is allowed, but missing tracks or failed audio verification still prevent import. Explicit flags alone do not prove different audio. |
| Coverage incomplete | The report names missing tracks and shows every expected position. Import verified upgrades now, keep staged files for later, or retry only missing tracks. Individual corrupt, lossy or otherwise ineligible files are excluded from partial imports. |
| No Tidal Lossless Version Available | This edition or a track is cataloged as HIGH/LOW (lossy). Approval stays disabled under the lossless policy. This does not prove every other Tidal edition is also lossy. Artist differences are shown separately with both names. |
| Retry missing tracks is blocked | Wait for any active or uncertain album download/import. Changed staged files or edition identity require review first. A failed submission is not blindly repeated; use reconciliation. Failed tracks already present in staging are kept rather than overwritten. |
| Backlog resolution appears again | Meaningfully changed editions, quality, baseline files, country or upgrade rules reopen a resolution. Routine unchanged lookups and timestamps do not. Resolved albums remain scheduled for checks; they are never permanently excluded. |
| Backlog preview changed or expired | Refresh Organize backlog and review the current recommendations. A stale batch is rejected before any selected resolution is applied. |
| Undo skipped some albums | Those albums have changed evidence or a newer decision. Undo leaves them intact instead of overwriting newer information. |
| Start is disabled | Wait for matching; check source readiness and whether any unattempted albums are ready. Test-run plans must contain exactly one album. |
| Only part of a plan downloaded | Read the full-plan progress and **Not started** entries. A completed batch is not necessarily a completed plan. **Start remaining** skips previously attempted albums. |
| MAX delivered 16-bit audio | MAX is a request, not proof of availability. Check the measured report and current Tidarr authentication profile. Consult the pinned hi-res fix; do not resample files to manufacture an upgrade. |
| Accept import takes time | The button immediately disables and shows **Submitting…**. Wait for the returned import status; do not resubmit through another tab. |
| Import failed or unknown | Staged files are retained. Inspect Lidarr's command and resulting inventory before any retry; uncertain submissions do not automatically resubmit. |
| Imported, cleanup needs attention | Import and staging cleanup are separate. Expand remaining-file reasons. Normal FLAC tag changes are handled by saved audio fingerprints; changed audio or permission failures are retained. Temporary errors retry up to three times; use **Retry cleanup** after resolving the cause. |
| “Existing library” still says 16-bit after import | The report keeps the baseline recorded at that attempt. It is not a live post-import library reading. |
| Storage hold | Check the 20 GiB tracked candidate budget, attributable temporary files and preserved copies. Do not delete an uncertain writer's output. The budget is admission accounting, not a hard filesystem quota. |
| Tidarr work is uncertain after restart | Use **Check Tidarr state** and inspect the exact known job. Do not blindly queue a second download. Pausing prevents the next submission; it does not cancel an active shared Tidarr writer. |
| Shared paths appear missing from a client | Refresh share listings and verify directly on the storage host. SMB caches/locking are not authoritative for database updates or final file checks. |

## Collect useful diagnostics

Record the plan URL, album, attempt date, visible state/reason, coordinator image tag and relevant sanitized container/Lidarr/Tidarr errors. Keep credentials, authentication responses, SQLite files and audio out of issues/Git. Use History to distinguish earlier attempts from current work.

For functional checks without real sources, run the two README smoke tests. They exercise disposable synthetic workflows and do not establish that a particular real album or Tidal session is currently available.


When edition selection waits while a scan is running, leave its waiting page open. The page automatically retries after the source's cooldown, and interactive metadata requests go ahead of subsequent background requests. An already running source request finishes normally. API users should honour the returned `Retry-After`; repeated refreshes cannot bypass the source cooldown.

Background backlog is intentionally gradual: up to 10 albums per 45–90 minute scheduled window, with longer waits after source rate limits. Startup and inventory refreshes do not authorize a whole-library burst. Check Status for next wake, batch progress, exclusions, failed checks and recent request totals before treating a slow queue as stuck. The coordinator cannot report direct Tidarr UI request counts or promise a numeric upstream quota. Do not repeatedly restart or issue searches to discover the limit.


Album history and request activity measure different things: backfilled successful lookup dates can increase Albums checked without increasing Requests. Estimated dates are not observed throughput. A blank backlog graph before tracking started is expected because previous last-check dates cannot reconstruct past backlog. Check the health explanation, next eligible deadline, cooldown, last real progress and recent batch outcomes before declaring the scheduler stalled. A growing backlog can reflect newly discovered albums; an overdue saved deadline with eligible work is a different signal from a scheduled wait or no eligible work.
