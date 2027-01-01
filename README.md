# Music Upgrader

**v2.0.0-beta.1** · Python package `2.0.0b1` · [GPL-2.0-or-later](LICENSE)

Music Upgrader V2 compares the files Lidarr reports with editions in Tidarr. It shows where you might gain quality, which tracks differ and which matches need a decision. You choose what to download in Tidarr and import through Lidarr. Music Upgrader saves decisions and verifies the result against Lidarr.

<p align="center">
  <a href="https://github.com/sgorman71/music-upgrader/actions/workflows/ci.yml"><img alt="CI status" src="https://img.shields.io/github/actions/workflow/status/sgorman71/music-upgrader/ci.yml?branch=main&amp;label=CI"></a>
  <a href="pyproject.toml"><img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-007ec6"></a>
  <a href="LICENSE"><img alt="license GPL-2.0-or-later" src="https://img.shields.io/badge/license-GPL--2.0--or--later-5555aa"></a>
</p>

![Upgrades dashboard with three potential upgrades, four albums to review and discovery paused](docs/images/upgrades.png)

## Start here

- **Run V2** — Follow the [deployment guide](docs/deployment.md) and use [Dockerfile.v2](Dockerfile.v2). The [example stack](docs/v2.portainer.yaml) opens on loopback port 8788 with password protection and no live discovery.
- **Connect providers** — Review the [V2 options](docs/configuration.md) and [request budget](docs/v2-service.md#enable-read-only-discovery) before enabling sync. New queues start paused.
- **Move from V1** — Follow [Transfer and switch](docs/v2-service.md#transfer-and-switch) with detached database copies. Keep the original database for recovery.
- **Explore saved evidence** — Run the [local preview](docs/offline-benchmark.md#local-discovery-portal) on a disposable copy without provider access.

## Daily workflow

| Where | What to do |
| --- | --- |
| **Upgrades** | Compare quality, sample rates and track lists. Open the edition in Tidarr. After import, choose **Verify Upgrade**. A matching higher-quality edition can also be verified under a separate Lidarr album. |
| **Review** | Confirm a proposed edition, [find missing albums](docs/v2-service.md#guided-matching) one at a time, or resolve a manual comparison. |
| **Library** | Search saved results by artist, album or outcome. Open an album for [Manual Match](docs/v2-service.md#manual-match), request history and decisions. |
| **Settings** | Check provider usage, pauses and cooldowns before troubleshooting delays. |

**Use Tidarr Edition** confirms the recording. Only a qualifying improvement appears in Upgrades. **Keep Mine & Defer** schedules another comparison in 30–60 days. Routine discovery covers eligible albums automatically. Verified 24-bit FLAC albums skip catalog checks until their inventory changes.

### How it works

In this example, you want a higher-quality copy of *Low Tide* by The Signal Lamps without losing a bonus track. The screenshots use sample data. To follow along with your own library, [enable sync](docs/v2-service.md#enable-read-only-discovery) and configure the [Tidarr edition link](docs/configuration.md#v2-runtime-options).

**1. Find the album.** Search **Library** by artist or title. *Low Tide* shows a possible Hi-Res upgrade, but only three of four tracks match.

![Library results with Low Tide and its unpaired track warning near the bottom](docs/images/library.png)

**2. Review the proposed match.** Go to **Review → Confirm Matches** and open *Low Tide*. You can also open the album directly from Library.

![Confirm Matches queue with Field Notes and Low Tide awaiting a decision](docs/images/confirm.png)

**3. Check what you would lose.** Expand **Compare tracks**. The Tidarr edition ends after “Long Way Home.” Only your copy has “Harbor Lights (Bonus).” Choose **Keep Mine & Defer** to wait, or **Use Tidarr Edition** if you want the three-track edition. Accepting the match saves your decision and leaves your files untouched.

![Side-by-side track lists showing Harbor Lights (Bonus) only in the library](docs/images/partial-edition-review.png)

**4. Import the edition separately.** In **Upgrades**, choose **Open edition in Tidarr**. Handle the download in Tidarr and the import in Lidarr. To keep the bonus track, make sure Lidarr will add a separate album before proceeding. Once the import finishes, return to Music Upgrader and select **Verify Upgrade**.

![Low Tide upgrade offer with Open edition in Tidarr and Verify Upgrade controls](docs/images/low-tide-upgrade.png)

**5. Check both copies.** Look for **Upgrade verified · Separate edition**. Lidarr reports 24-bit FLAC at 96 kHz for all three imported tracks. The original remains at 16-bit FLAC and 44.1 kHz. Use **View verified edition in Lidarr** to inspect the new copy.

![Verification result showing both qualities and the accepted edition in decision history](docs/images/separate-edition.png)

If verification stays pending, [check the imported files](docs/troubleshooting.md) and review the [verification rules](docs/v2-service.md#upgrades-and-verification).

## Reference

| Guide | Covers |
| --- | --- |
| [Architecture](docs/architecture.md) | Evidence, decisions and quality checks |
| [Configuration](docs/configuration.md) | Runtime flags, access and provider limits |
| [Operations](docs/operations.md) | Release checks, backups and rollback |
| [Troubleshooting](docs/troubleshooting.md) | Missing results, import verification and discovery delays |
| [Offline benchmark](docs/offline-benchmark.md) | Replay and interpretation of historical evidence |
| [Optional Tidarr patch](docs/tidarr-hires-fix.md) | Separate, pinned build for a historical Tidarr issue |

## Development and tests

Use Python 3.11 or later. CI and both images pin Python 3.15.3. Start in a fresh checkout.

```bash
git clone https://github.com/sgorman71/music-upgrader.git
cd music-upgrader
```

The direct application dependencies are Flask 3.1.3, Waitress 3.0.2 and Mutagen 1.48.1. [requirements.lock](requirements.lock) pins their complete transitive dependency set and artifact hashes; install that lock rather than only the direct packages.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.lock
source .venv/bin/activate
scripts/check.sh
.venv/bin/python scripts/check-docs.py
.venv/bin/python scripts/smoke-test.py
.venv/bin/python scripts/metadata-smoke-test.py
```

`check.sh` runs unittest, Python compilation and build-pin validation; there is no separate configured linter/typechecker. Both smoke tests use temporary loopback servers and synthetic data, not real services or acquisitions. Decoder-dependent checks skip without FFmpeg; JavaScript checks skip without Node. CI uses the pinned Python image and runs `check.sh`. The [V2 delivery workflow](.github/workflows/delivery.yml) builds Linux AMD64 images. Every push to `main`, including documentation changes, can update the production image after checks pass. See [managed delivery](docs/deployment.md#managed-delivery) for publishing and rollback.

Inspect V2 options without starting a server or contacting a provider.

```sh
PYTHONPATH=src .venv/bin/python -m music_upgrader.v2_runtime --help
```

The smoke scripts exercise the legacy coordinator. The full suite also covers V2. FFmpeg is useful for the legacy audio tests. V2 needs no staging or music volume. Keep databases, exports, credentials and site-specific manifests outside Git.

## Legacy coordinator

The default [Dockerfile](Dockerfile), package entry point and HTTP CLI target V1. Existing installations can use the [V1 operator walkthrough](docs/operations.md#v1-operator-walkthrough) and [V1 configuration reference](docs/configuration.md#legacy-v1-configuration). V1 planning, acquisition and import endpoints are absent from V2.

## License and distribution

[Music Upgrader](NOTICE) is free software under the [GNU GPL version 2 or later](LICENSE). The V1 coordinator uses Mutagen 1.48.1 for metadata. The V2 image omits Mutagen and FFmpeg. Both images include the project license and notice under `/app`.

Before distributing an image, preserve third-party notices and provide corresponding source and build instructions for the exact revision being distributed. Check the licenses of the actual base image, system packages, codecs and bundled assets separately. A link to the current main branch alone does not establish the source for an older build.
