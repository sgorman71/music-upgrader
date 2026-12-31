# Optional pinned Tidarr hi-res patch

V2 discovery works without this patch. A Hi-Res catalog label indicates a possible upgrade. Use [Verify Upgrade](v2-service.md#daily-use) to check the files Lidarr reports after import. Check the delivered audio separately if you need to validate decoding or fidelity.

## When the patch applies

This derivative Tidarr build addresses a historical authentication profile that could return CD-quality stereo despite MAX requests. Investigate the installed Tidarr version and actual delivered files before considering a separate Tidarr change. An incomplete catalog comparison alone does not establish this issue.

## Pinned build

The build pins upstream patch `d8a9e7703ccc4cbae35cf848075192e17ed3a363` and Tidarr source `92ca49ef19b6af7fc40ee616bd563c14d8902cac`. The adaptation preserves error-classification imports, UTF-8 subprocess locale and package scripts. These are build inputs, not a claim about the latest upstream release.

[build-tidarr-hires.py](../scripts/build-tidarr-hires.py) downloads the pinned source and patch from GitHub. The example below prepares them in a temporary directory and discards it on exit. It requires network access and skips the Portainer build.

During a full build, the [Dockerfile](../docker/tidarr-hires.Dockerfile) installs dependencies from the frozen upstream lockfile, compiles and runs the Tidal PKCE test, then builds the backend and frontend on the pinned image. The helper does not deploy the image.

```sh
.venv/bin/python scripts/build-tidarr-hires.py --prepare-only
scripts/check.sh
```

## Deployment and rollback

Back up Tidarr configuration, authentication and queue state before replacing its image. Preserve shared-stack service settings and mounts. Keep a patched service excluded from automatic image updates while relying on this source pin. Keep Tidarr image changes separate from Music Upgrader releases.

Complete any required upstream sign-in in Tidarr's UI. Authentication redirects and tokens must never enter Git, issues or logs. Verify delivered files and full decoding; MAX and catalog labels do not prove actual resolution. Retain the previous image and matching configuration for rollback.

Check upstream compatibility before replacing these pins. Deployment receipts and album-specific testing results belong in private environment documentation.
