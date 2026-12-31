# Deployment guide

## Deploy V2

Use a Linux Docker engine with Compose or Portainer. Start from a clean, tested commit and the [V2 stack example](v2.portainer.yaml). The ordinary Dockerfile builds the legacy service.

1. Follow [Build and start](v2-service.md#build-and-start). Make the tagged image available to the target engine and replace the example image tag in a private copy of the stack.
2. Prepare a private local state directory writable by UID/GID 10001 for the default build. Mount the password hash and session secret read-only with owner-only permissions readable by that user. See [secret provisioning](#prepare-state-and-credentials) for the shared helper. V2 uses no CLI token, staging directory or media mount.
3. Keep the loopback mapping for a local trial. For private network access, update the published address and trusted hostname together. Use HTTPS and secure cookies for a TLS deployment.
4. Start with sync disabled. Check readiness, sign in and inspect Library. An empty new database has no albums until inventory runs. For migration, follow [Transfer and switch](v2-service.md#transfer-and-switch) before connecting providers.
5. Configure [provider access and request limits](configuration.md#v2-runtime-options) only when authorized. Resume a new queue in Settings. Check the first completed comparison, then confirm that counters and deadlines survive a restart.

For the example loopback mapping, run these checks on the Docker host.

```sh
curl -fsS http://127.0.0.1:8788/healthz
curl -fsS http://127.0.0.1:8788/readyz
```

Readiness checks the configured worker thread. Provider authentication, budget and inventory progress need separate checks in Settings. See [V2 recovery](operations.md#v2-backup-and-recovery) before replacing an existing image.

## Managed delivery

The [delivery workflow](../.github/workflows/delivery.yml) runs on pull requests and every push to `main`, including documentation changes. Pull requests stop after validation. For pushes, [commit selection](../scripts/commits.py) requires the previous tip on the new tip’s first-parent history and accepts 1–256 new commits.

For each revision, the [candidate workflow](../.github/workflows/candidate.yml) runs tests, documentation checks and both synthetic smoke checks. It builds `Dockerfile.v2` for Linux AMD64 and checks readiness with disposable state, networking disabled and provider sync off.

On a push, the workflow uses the GitHub Actions token to publish or verify `ghcr.io/sgorman71/music-upgrader:sha-<full-commit-SHA>`. If manifest lookup fails, it checks GitHub Packages before pushing. It pulls the resulting digest and compares the image ID with the tested build. To reproduce a build, check out the revision in the image label and follow the V2 build instructions above. Preserve the license and notice files.

Only successful first-parent commits qualify for [promotion](../scripts/promote.py). The `DEPLOYMENT_TOKEN` repository secret grants access to update the private deployment manifest by digest. The script skips revisions already promoted or superseded. Check the Portainer polling interval in the target environment and verify the running digest, mounted state and readiness independently.

For rollback, restore a compatible digest in the private manifest while preserving the last promoted revision. Follow [V2 recovery](operations.md#v2-backup-and-recovery) for state compatibility. The weekly [retention review](../.github/workflows/retention.yml) lists up to five recent SHA-tagged builds and never deletes images.

## Legacy V1 deployment

The remaining sections apply only to the V1 coordinator.

## Requirements

Use a Linux Docker engine and Docker Compose v2, or Portainer managing that engine. Build on the target architecture; the template does not force one. The image includes Python, FFmpeg and locked dependencies. No Node runtime, registry account or frontend build is required on the deployment host.

Real operation requires reachable existing Lidarr and Tidarr, a valid Tidal session in Tidarr, a Lidarr API key, and shared staging. Do not create duplicate download services. The coordinator does not mount your music library or Docker socket.

Examples use `/srv/music-upgrader/state`, `/srv/music-upgrader/secrets`, `/srv/media/staging` and `/srv/tidarr/processing`. Replace these in a protected manifest outside Git. Application configuration uses flags and protected files, not `.env`.

## Build a pinned image

Clone on the Docker host and build a reviewed, clean commit:

```bash
git clone https://github.com/sgorman71/music-upgrader.git
cd music-upgrader
git status --short
revision=$(git rev-parse HEAD)
image_tag="music-upgrader:$(git rev-parse --short=12 HEAD)"
docker build --tag "$image_tag" .
docker image inspect "$image_tag" --format '{{.Id}}'
```

Record the full revision and image ID privately. The automated image build targets V2 only. The Dockerfile pins its base image, package snapshot, FFmpeg and dependencies. Investigate build failures rather than substituting floating pins.

The image defaults to non-root `10001:10001`. Preserve existing numeric ownership using `--build-arg APP_UID=YOUR_UID --build-arg APP_GID=YOUR_GID` and the same `user` in the manifest. Do not recursively change an existing shared staging tree to match the example. Choose an identity and host ACLs compatible with Tidarr and Lidarr.

## Prepare state and credentials

For a new installation, create protected directories on the Docker host:

```bash
sudo install -d -m 700 -o 10001 -g 10001 /srv/music-upgrader/state
sudo install -d -m 700 /srv/music-upgrader/secrets
```

Prepare staging and optional processing directories through your existing services' administration. The coordinator needs readable/writable staging for scoped cleanup, and writable state. Lidarr must see the same staged content. Source and the container root filesystem remain read-only.

From a trusted machine with the locked Python dependencies installed as described in the README, provision credentials interactively:

```bash
.venv/bin/python scripts/provision-local-secrets.py /protected/path/music-upgrader-secrets
```

The helper prompts for the admin password and creates `admin-password-hash`, `cli-token` and `session-secret` without printing secrets. It refuses to overwrite files. Securely transfer them to the host secrets directory. Create `lidarr-api-key` using the interactive [Configuration example](configuration.md#enable-metadata-in-local-development), changing the destination. Add a protected Tidarr API-key file if that service requires one.

On the Docker host, assign each secret file to the container UID/GID and mode `0400` or `0600`. The application rejects group/world-accessible secret files. The containing host directory can remain root-only because Docker mounts individual files. Never commit secrets or runtime state. Preserve existing secrets when transitioning an installation.

## Configure the manifest

Copy [the Compose/Portainer template](local-deployment.portainer.yaml) outside the checkout. Replace:

- `REPLACE_WITH_COMMIT_TAG` with the image's 12-character commit suffix.
- Example host paths, bind address and service origins. `lidarr.example` and `tidarr.example` are placeholders. Container `localhost` means the coordinator itself.
- Runtime `user` when preserving existing ownership.
- Catalog country if US is unsuitable.

The template maps shared host staging to coordinator `/staging`. Add `--lidarr-staging` and its value to `command` if Lidarr sees that directory somewhere other than default `/data/staging`. Tidarr output must map to those same files. Verify all three mappings before downloads. Remove both the processing mount and `--tidarr-processing-root` when optional temporary-storage accounting is unavailable. Authenticated Tidarr also needs an individual read-only key mount and `--tidarr-api-key-file /run/secrets/tidarr-api-key`.

Keep loopback binding unless you have a reviewed private access arrangement. Use an SSH tunnel or trusted private connection for remote administration; HTTP does not encrypt credentials. Do not expose the service directly to the Internet. Container networking must reach Lidarr and Tidarr.

The example disables automatic restart and image updates. Start explicitly after host reboots, or choose a deliberate restart policy. No library or Docker socket mount is needed.

## Start and verify

```bash
docker compose -f /protected/path/compose.yaml config --quiet
docker compose -f /protected/path/compose.yaml up -d --pull never coordinator
docker compose -f /protected/path/compose.yaml ps
```

For Portainer, select the correct Docker endpoint, paste the complete reviewed manifest, and deploy without pulling: the image must exist on that endpoint. Do not update a shared Tidarr stack for coordinator releases.

Open `http://127.0.0.1:8787/login` on the host or forwarded address. Sign in and inspect Browse library, Upgrades → All albums, System health, Plans, History and Settings. Health checks establish only that login responds; separately verify image identity and mounts. Discovery and Lidarr synchronization start automatically under saved limits. Downloads/imports require explicit actions. Do not perform real downloads, imports, history deletion or catalog probes as deployment tests. Check integrity/schema using [Operations](operations.md#backup-and-migration).

## Existing installation transition

Back up stopped state and save the previous image/manifest first. Preserve UID/GID, paths, secrets, source origins and Lidarr staging mapping. Build with the existing ownership arguments and retain that user in the private manifest. The earlier repository transition alone required no data conversion. The watchlist release advances the application database to schema 17; preserve a matching stopped-state backup before startup. Deployment does not automatically resolve any backlog rows.

Finish or reconcile external work before updating only the coordinator. Preserve settings.json, password override, database sidecars and candidate artifacts. Never run two coordinators against one database. Keep the old image and matching state for rollback. See [Operations](operations.md).

## Optional Portainer helpers

[nas-build.py](../scripts/nas-build.py) requires a clean checkout, including untracked files. It builds V1 by default. With `--v2` it only builds the image and rejects stack updates. The [optional Tidarr helper](tidarr-hires-fix.md) alone supports `--prepare-only`.

For remote builds, check each helper’s `--help`. Supply `--portainer-url` (origin without `/api`), `--endpoint-id`, `--endpoint-name` and a supported credential option. Keep actual invocations private.

Coordinator stack updates require both `--stack-file` and `--stack-id`. The complete-manifest update sends an empty Portainer environment list; use the UI if your stack depends on saved environment entries. Neither helper is needed for standard Docker deployment.
