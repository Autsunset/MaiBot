# Autsunset NAS Deployment

The development source is this fork. Do not develop by copying replacement
modules into the running NAS container.

## Upgrading from 1.3.19 to 1.4.11

The old `deploy/Dockerfile.autsun` is for 1.3.19 only. Use the root
Dockerfile for a clean rebuild. An offline upgrade may reuse the verified
Python 3.13 / Playwright 1.58 system layer, but must replace the old source
tree, install the new runtime requirements including the matching dashboard
wheel, check installed dependencies and expose the bundled ffmpeg binary.

Persist `./data/MaiMBot-host:/MaiMBot/host` and `./data/MaiMBot-bots:/MaiMBot/bots`
in addition to the existing core mounts. The host adopts the original bot in
place. Its registry, WebUI settings and shared model catalog must survive
container replacement. In an isolated copy, call `open_workspace` before
initializing the bot and point `MAIBOT_SHARED_MODEL_CATALOG` at the trial
host's `model_catalog.toml`. Compare model definitions and task assignments,
not just the old model file: the definitions move to that catalog.

Check database integrity and message counts before and after the migration.
The new jargon schema expands baseline rows into scoped entries, so the total
number of jargon rows may increase. Keep a stopped-state copy of configuration,
data, plugin data and Compose together. On rollback restore that matching set
and isolate the new host directories before trying the upgrade again.

## Image construction (1.3.19 only)

`deploy/Dockerfile.autsun` layers the fork over the official 1.3.19 runtime
published from upstream commit
`c6429547af711555e3d4d1b8d04b413572cb616c`. Its default base is pinned by
manifest digest. It rejects a different `pyproject.toml` rather than silently
using stale dependencies. If dependencies change, rebuild the full runtime
with the root Dockerfile or deliberately update the verified base.

Build from committed source only, not from a live workspace containing private
configuration:

```bash
revision=$(git rev-parse HEAD)
git archive --format=tar HEAD |
  docker build -f deploy/Dockerfile.autsun \
    --build-arg SOURCE_REVISION="$revision" \
    -t "maibot-autsun:1.3.19-${revision:0:8}" -
```

For an offline NAS, transfer and load the verified official runtime archive.
Verify its image identity and upstream revision before assigning a local base
tag. The same build can then use
`--build-arg MAIBOT_BASE=maibot-autsun:base-c6429547`. Keep the original
manifest digest in the private deployment receipt.

## Upgrade procedure

1. Record the running image, source hashes, Compose configuration, model
   assignments, mounts and networks. Keep the old image available locally.
2. Make private configuration copies and a consistent SQLite online backup.
   Never copy a live database without accounting for its WAL.
3. Test configuration and database initialization on isolated copies using
   `MAIBOT_INSTANCE_DIR` and `MAIBOT_INITIALIZE_ONLY=1`, with networking
   disabled. Explicitly call `config_manager.initialize()` and
   `initialize_database()`. Compare preserved configuration values and table
   row counts; inspect any changes before continuing.
4. Stop only the core service, then take fresh recovery copies before allowing
   the new application to migrate production data.
5. Select the versioned fork image in Compose. Remove only obsolete
   full-module patch mounts whose changes are already baked into the image.
   Preserve the old patch files, configuration, plugins, data, networks,
   certificates and model assignments.
6. Start only core with `docker compose up -d --no-deps --pull never core`.
   Do not recreate NapCat, embedding services or model workers.
7. Verify image revision, schema version, WebUI, plugin and transport status,
   embeddings, text and vision requests, and model image-budget behavior.

Rollback after a database or configuration migration requires stopping core
and restoring the matching recovery copies before starting the saved old
image. Merely switching the image back is not a complete rollback.

Deployment receipts and backups belong in private operational storage, never
in Git. GitHub pushes and upstream merges do not deploy the NAS automatically.

## Isolated local speech recognition

The NAS has a separate FunASR service at `/vol1/1000/docker/funasr`, managed by
its own `compose.yaml` and the `funasr-asr` container. Its image is
`funasr-sensevoice:v0.2.6-vulkan-20261102`. This does not replace or reconfigure
the existing `llama-cpp` model router.

- The FunASR `runtime-llamacpp-v0.2.6` Vulkan binary runs
  `models/sensevoice-small-f16.gguf` with an explicit `--backend vulkan`.
- The model belongs to the FunASR directory, not the existing llama.cpp models
  directory. Its original SHA-256 is preserved.
- A small standard-library HTTP layer provides authenticated
  `/v1/audio/transcriptions` and `/v1/models` endpoints. FFmpeg normalizes
  supported audio to 16 kHz mono PCM before inference.
- The API has bounded uploads, audio duration, queueing and native execution.
  One GPU inference runs at a time; each request starts a native process.
  The public fixture `samples/asr_example_zh.wav` is a required startup GPU
  recognition check, not a disposable user upload.
- Only loopback port `18083` is published. MaiBot reaches the service over its
  existing Docker network. The independent API key stays in
  `secrets/api-key.txt`, not Compose environment variables or Git.

The production provider is `FunASR-LocalGPU`, and the `voice` task selects
`SenseVoice-small`. This configuration is hot-reloaded; old cloud model entries
remain available but are not automatic voice fallbacks. Other task assignments
are preserved. The ordinary chat-model test is not an ASR test; verify using
the transcription interface or an actual incoming voice message.

Private receipts are under the service's `deployments/` directory. The
pre-change MaiBot configuration and voice verification receipts are under
`data/maintenance/funasr-20261102/` in core. Review later changes before restoring
a whole configuration backup; do not overwrite unrelated subsequent edits.
ASR maintenance must target its own Compose project, never recreate the
existing model router, core or NapCat as an incidental dependency.
