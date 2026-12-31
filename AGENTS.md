# Working agreements

- V2 is the primary service. Start with [README](README.md), the [V2 workflow](docs/v2-service.md) and [architecture](docs/architecture.md). Build V2 with `Dockerfile.v2`. The default Dockerfile and HTTP CLI target V1.
- Inspect status and applicable instructions before editing. Present a preflight and obtain approval for behavior or data changes. Deployment and live provider experiments require explicit authorization.
- Keep V2 provider access read-only. Preserve request accounting, cooldowns, history and independent quality checks. Use detached evidence for replay and migration. Never run a second writer against live state.
- Preserve V1 automation and the shared service behind its web and API operations. Its CLI uses HTTP only. Existing Tidarr download and verification jobs require authorization. Only explicit owner decisions may import verified tracks through Lidarr or clean up corresponding staged files. Never import automatically.
- Keep credentials, authentication responses, databases, media and artifacts out of Git. Put scripts in `scripts/`, guides in `docs/` and private scratch data in ignored `inbox/`.
- Use Python 3.11+, unittest and SQLite migrations. Use the existing locked environment. Obtain approval before installing packages.
- Run `scripts/check.sh` and, for documentation, `python3 scripts/check-docs.py`. Run both loopback smoke checks from the [development guide](README.md#development-and-tests). Keep documented flags, commands, workflows and links aligned with source.
