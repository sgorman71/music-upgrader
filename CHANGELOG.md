# Changelog

## Unreleased

### Added

- Verify a higher-quality edition imported as a separate Lidarr album while keeping the original album and its discovery schedule (`1f720d8`).

### Security

- The V1 import API returns a fixed review message with HTTP 409 and the existing review link. Permission tests use an inert fixture.

**v2.0.0-beta.1** is the development baseline. The Python package uses the equivalent `2.0.0b1` spelling.

### Changed

- Validate V2 images in isolation, publish commit tags to GHCR and promote mainline builds by digest (`e3628b5`). Check package versions before pushing a missing tag (`6a5cf9e`).
- Group routine Python, Docker and GitHub Actions updates by ecosystem each month (`983fd35`).

## Selected project history

### Added

- Prefill Tidal requests from album details and missing-album review (`5419349`).
- Verify improvements in FLAC sample rate and display rates in kHz throughout the portal (`c663ea9`).

### Changed

- Moved watch checks into routine discovery and added album years to Review (`1559a81`).

### Fixed

- Count completed manual assessments and explain why tracks are unavailable (`5251ab7`).
- Check imported files against accepted editions and retain warnings about omitted tracks (`742b7fb`).
