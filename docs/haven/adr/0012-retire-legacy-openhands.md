# ADR-0012 — Retire the legacy OpenHands 1.10 runtime

**Status:** Owner decisions recorded on
[issue #292](https://github.com/jimbobsyouruncle/haven/issues/292) on
2026-12-19. This document records them, the rollback and data-retention
disposition, and the plan for the change. Step 2 of the change plan (runtime
retirement) is implemented in source; see "Implementation status" below.
**Nothing here is deployed or runtime-verified.**
**Related:** [HAVEN-OPS-016](../DECISIONS.md),
[ADR-0006](0006-installation-root.md) (deployment and rollback policy),
[ADR-0008](0008-persona-runtime-isolation.md),
epic [#233](https://github.com/jimbobsyouruncle/haven/issues/233) and
fleet acceptance [#238](https://github.com/jimbobsyouruncle/haven/issues/238).

## Context

Authenticated Agent Canvas (`haven-canvas.service`, image
`ghcr.io/openhands/agent-canvas`) is the accepted coding path. The legacy
OpenHands 1.10 UI and controller (`haven-openhands`, image
`docker.openhands.dev/openhands/openhands:1.10`) still runs from the
`openhands/docker-compose.openhands.yml` overlay. It mounts the host Docker
socket, publishes a `172.17.0.1` webhook bind for its sandboxes and starts
sandboxes from the derived image
`ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid`. Canvas does not
use that overlay, that image or that controller.

## Owner decisions (2026-12-19)

1. **Hermes.** No Hermes workflow needs OpenHands. Hermes moves to the
   read-only reference tree at `/agent-repos` only. Its `/workspace` and
   `/agent-repo` mounts of `${OPENHANDS_WORKSPACE}` are removed, and the
   internal `coder-net` network is removed.
2. **Data retention.** `OPENHANDS_STATE_DIR` (including `.keys`,
   `openhands.db` and `settings.json`) and the conversations under
   `${OPENHANDS_WORKSPACE}/conversations/` stay in place on the host.
   Existing backup snapshots that contain them age out under the normal
   backup retention policy. Deleting any of this data needs a later, separate
   owner approval.
3. **Firewall and checks.** Removing the OpenHands rules from
   `scripts/sandbox-firewall.sh` and changing what `doctor.sh` expects of
   `coder-net` is approved.
4. **Sequencing.** The runtime retirement waits for lane A's active work
   (#383) to merge, because most edits are in lane A files.

## Rollback disposition

ADR-0006 has no automatic rollback. The supported rollback for this
retirement is: revert the retirement PR on `main` through the normal owner
merge, and let the normal deployment bring the overlay back. This works
because the data in decision 2 stays in place. It also needs the pinned 1.10
and agent-server images to still be pullable (or cached on the host); the
retirement does not delete them from the registry. The overlay file itself is removed only
once the retirement has run cleanly, so a revert restores it intact.

Consequences:

- New backup snapshots stop capturing OpenHands state once the retirement
  lands. Until the older snapshots age out, they are the off-host copy; after
  that, the on-host directories are the only copy.
- `scripts/prune-conversations.sh` (the `haven-prune` timer) moves stale
  conversations to a quarantine root and deletes quarantine runs older than
  `HAVEN_PRUNE_QUARANTINE_RETENTION_DAYS` (default 90). With OpenHands
  retired, that deletion would remove retained conversations without a new
  approval. The retirement change must therefore stop the sweep from moving or
  deleting OpenHands conversations, for example by disabling the timer. Data
  already in the quarantine root is left as it is.
- Removing the service drops the host Docker socket mount and the
  `172.17.0.1:${OPENHANDS_PORT}` bind. The status container keeps its own
  socket mount; that is out of scope here.

## Change plan

Each step is a separate PR and needs its own implementation approval.

1. **This record** (documentation only).
2. **Runtime retirement** (after #383 merges): remove `haven-openhands` from
   the deploy path, `install.sh`, `doctor.sh`, backup and restore,
   `collect-diagnostics.sh`, the status service (`OPENHANDS_URL`), the Hermes
   overlay and `coder-net`, `scripts/sandbox-firewall.sh`, the prune timer, and
   the tests that cover them. Keep the data in decision 2. After the owner
   merge and deployment, confirm on the host that `haven-openhands` is gone,
   Canvas and Hermes are healthy, and `doctor.sh` has no false warnings.
   The deploy already runs `compose up --remove-orphans`, so dropping the
   overlay removes the container on the normal deploy; the owner checks the
   result on the host.
3. **CI and image publication** (lane B): retire
   `.github/workflows/sandbox-image.yml`, the Dependabot entry for
   `/openhands/agent-server`, and the overlay's `docker compose config` steps
   in `validate.yml`, then the overlay file, `openhands/agent-server/`,
   `openhands/scripts/openhands-control.sh` and stale documentation. Canvas
   files under `openhands/` stay.
4. **Data deletion**: only with a later, separate owner approval.

## Implementation status (step 2)

Implemented in source on the runtime-retirement PR (Refs #292); not deployed
or runtime-verified:

- The deploy, `doctor.sh`, backup, `collect-diagnostics.sh` and
  `scripts/reset-passwords.sh` no longer pass the OpenHands overlay, so the
  normal deploy removes `haven-openhands` as an orphan. `install.sh` then stops
  (never removes) any `oh-agent-server*` sandbox container and removes the
  `haven-coder` network if it is empty.
- The status service drops `OPENHANDS_URL`, the OpenHands tile and probe.
- Hermes joins only the `haven` network and mounts only `/agent-repos`
  (read-only); `coder-net` is removed from `docker-compose.yml`.
- `scripts/sandbox-firewall.sh` no longer installs the app control-path
  ACCEPTs, and deletes the exact retired shapes it finds (and the DROP of a
  bridge that no longer exists, only when every protected network resolved).
- `install.sh` no longer installs or runs the conversation prune, and disables
  an installed `haven-prune.timer` (unit files kept). Workspace preparation
  is no longer run.
- New backup snapshots no longer capture `OPENHANDS_STATE_DIR`;
  `backup/restore.sh` still restores it from an older snapshot.
- `doctor.sh` warns if `haven-openhands` or an `oh-agent-server*` sandbox is
  still running, or if Hermes still carries a retired clone mount.

Owner decision (2026-12-19, [issue #292](https://github.com/jimbobsyouruncle/haven/issues/292#issuecomment-7875078023)):
the cross-lane edits (Hermes compose, `status/app.py`, and the firewall script
including its `remove_retired_rules` helper) ship in this one lane A PR.
`.github/workflows/validate.yml` changes only to drop the overlay from the
`docker compose config` file set: the overlay still joins `coder-net`, which no
longer exists in `docker-compose.yml`, so the old three-file parse would be
refused. Tests prove the overlay file still exists and that a deploy leaves
`OPENHANDS_STATE_DIR` and `${OPENHANDS_WORKSPACE}/conversations/` intact. The
workspace git ACL grant needs no move: its only caller ran the workspace
refresh that this step removes.

Deferred to step 3 (no runtime effect once the service is gone): the
`OPENHANDS_*` settings in `install.sh` env rendering and `.env.example`, the
image-pin migrations, the dead OpenHands probes in `doctor.sh` (sandbox image,
section 5 and the startup grace, which now report skips), the unused
`grant_workspace_git_acl` helper, `scripts/setup-agent-workspace.sh`,
`scripts/prune-conversations.sh` and its units, `bootstrap.sh`/`uninstall.sh`
references, the overlay file and `openhands/` tooling, and the CI and image
publication listed above.

## Implementation status (step 3)

Implemented in source on the CI-and-image-publication PR (Refs #420); not
deployed or runtime-verified:

- `.github/workflows/sandbox-image.yml` and the Dependabot entry for
  `/openhands/agent-server` are removed. No required check is touched.
- The overlay file, `openhands/agent-server/`, `openhands/scripts/openhands-control.sh`,
  `openhands/sandbox-gitconfig` and `openhands/prompts/` are removed, with the
  overlay's references in `bootstrap.sh`, `uninstall.sh`, the install and
  diagnostics permission lists and the docs. Canvas files under `openhands/`
  stay. Registry images are not deleted. `OPENHANDS_STATE_DIR` and the
  conversations are untouched.
- A revert of the step 2 and step 3 PRs restores the overlay and image build.

Still deferred (lane A, larger than the cross-lane allowance; follow-up issues
needed): the `OPENHANDS_*` settings in `install.sh` env rendering and
`.env.example`, the image-pin migrations and their tests, the dead probes in
`doctor.sh`, `grant_workspace_git_acl`, `scripts/setup-agent-workspace.sh`,
`scripts/prune-conversations.sh` and its units. Step 4 (data deletion) still
needs a separate owner approval.

## Reference inventory (main at 47b49eb, 2026-12-19)

| Area | Files |
| --- | --- |
| Service definition | `openhands/docker-compose.openhands.yml`, `openhands/agent-server/Dockerfile`, `openhands/sandbox-gitconfig`, `openhands/scripts/openhands-control.sh`, `openhands/prompts/` |
| Compose and Hermes | `docker-compose.yml`, `docker-compose.yml.tmpl` (`coder-net`, `OPENHANDS_URL`), `hermes/docker-compose.hermes.yml` (`/workspace`, `/agent-repo`, `coder-net`) |
| Deploy and host | `install.sh`, `scripts/bootstrap.sh`, `scripts/deploy-host.py`, `scripts/deploy-image-gate.sh`, `scripts/setup-agent-workspace.sh`, `scripts/lib/haven-env.sh`, `scripts/lib/installer-env-render.sh`, `.env.example` |
| Firewall | `scripts/sandbox-firewall.sh` |
| Health and diagnostics | `doctor.sh`, `collect-diagnostics.sh` |
| Backup and restore | `backup/backup.sh`, `backup/restore.sh`, `backup/backup-containers.sh`, `backup/README.md`, `scripts/prune-conversations.sh`, `deploy/haven-prune.service` |
| CI and publication | `.github/workflows/sandbox-image.yml`, `.github/workflows/validate.yml`, `.github/dependabot.yml`, `.github/CICD.md`, `scripts/ci-parity.sh`, `.ip-literal-allowlist` |
| Tests | About 30 `scripts/test-*` files, including `test-backup.sh`, `test-doctor-*.sh` and `test-agent-image-*.sh` |
| Documentation | `README.md`, `SECURITY.md`, `SECURITY_SUMMARY.md`, `openhands/README.md`, `hermes/README.md`, `docs/TROUBLESHOOTING.md` and the identity and rename inventories |
