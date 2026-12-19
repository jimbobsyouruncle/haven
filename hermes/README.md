# `hermes/` — Hermes Agent system orchestrator

Hermes Agent is a persistent memory and skill orchestration engine. It sits alongside Open
WebUI, stores long-term user context and acquired skills in `hermes_data/`, and provides a
framework for custom tool skills. It runs as its own container, `hermes-agent`, and reaches
the OpenHands API by service name over a private network.

| File | Purpose |
|---|---|
| `docker-compose.hermes.yml` | Compose overlay adding the `hermes` service |
| `Dockerfile` | Builds the image: a pinned Hermes Agent install plus the Hermes WebUI |
| `patches/0001-kanban-prompt-body-chars.patch` | The one local patch the build applies to the pinned Hermes checkout |
| `patches/webui/0001-haven-agent-guard.patch` | The local patch the build applies to the pinned WebUI checkout: every WebUI-built agent registers the declared `pre_tool_call` hooks for its profile (and refuses to start if one is not registered) and is capped to the effective `platform_toolsets.cli` (#401) |
| `test_webui_agent_guard.py` | Offline fixtures for that patch, read from the patch itself |
| `patches/0002-haven-managed-scope-dir.patch` | Fixes the Hermes managed configuration directory at `/etc/hermes`; no environment variable selects or disables it (#365). Applied to every copy of the Hermes source in the image |
| `agent-hooks/secret-guard.py` | The `pre_tool_call` secret guard. The image installs it root-owned `0555` at `/opt/haven/agent-hooks/secret-guard.py` (#365) |
| `managed/config.yaml` | The root-owned managed layer, installed at `/etc/hermes/config.yaml`: declares the guard for every profile, fail-closed, and pins hook consent (ADR-0010 option B) |
| `managed/managed.env` | Installed at `/etc/hermes/.env`: pins process settings that affect hook loading, applied after every profile `.env` |

The image installs the base CLI tooling its own harnesses need: `git`, `curl`, `coreutils`,
`findutils`, `build-essential`, `libxi6`, plus **`sqlite3`**, **`jq`**, **`rsync`** and
**`restic`** (`apt-get install --no-install-recommends`, apt lists cleaned in the same layer).
A runtime `apt-get install` cannot supply them — the runtime uid has no root and the image
cleans the apt lists — so they are baked in. `scripts/test-backup.sh` needs `sqlite3` and
`rsync`, `backup/backup.sh` and `backup/restore.sh` need `restic`, and `collect-diagnostics.sh`
needs `jq`.

The image also ships the **GitHub CLI (`gh`)** at a pinned version, `2.103.0`, installed from the
upstream release tarball and verified by sha256 before extraction. The kanban PR-acceptance gate
(`hermes_cli/kanban_pr_acceptance.py`) shells out to `gh api ...` when a card completes, so `gh`
must be callable by the runtime uid inside the container. It cannot be installed at runtime — the
runtime uid has no root and the image cleans the apt lists — and `gh` is not in the Debian repos,
so it is a pinned tarball layer, root-owned at `/usr/local/bin/gh`. The gate authenticates with a
`GH_TOKEN` (or `GITHUB_TOKEN`) key supplied in the **assignee profile's `.env`**
(`hermes_data/profiles/<profile>/.env`); that value is an owner-supplied secret entered through a
masked prompt and is never baked into the image or any tracked file. With no token the gate fails
closed ("GitHub acceptance evidence unavailable"), which is the intended behaviour. Key names
only are documented here; see [`../SECURITY.md`](../SECURITY.md#github-credential-separation) and
[`../docs/TROUBLESHOOTING.md`](../docs/TROUBLESHOOTING.md).

The service is defined only in the overlay. Compose must always run with all three files —
`docker-compose.yml`, `openhands/docker-compose.openhands.yml`,
`hermes/docker-compose.hermes.yml` — because a run that omits an overlay treats its service
as an orphan and `--remove-orphans` deletes it. `install.sh`, `doctor.sh` and
`openhands/scripts/openhands-control.sh` all pass the full set.

---

## Both code trees are pinned in the image, outside the data volume

Neither the Hermes Agent code nor the WebUI code is stored in `hermes_data/`. The image
builds **two** pinned trees, both root-owned and outside every mount:

| Tree | Path | Pin |
|---|---|---|
| Hermes Agent | `/opt/hermes-agent` | `HERMES_COMMIT=3d0a61ac94e1181985177fdd975c4efeb478e9b7`, plus the local patches in `patches/` |
| Hermes WebUI | `/app` | `HERMES_WEBUI_COMMIT=1e2e4dde6520e5d96bb5b20dfb2f65aa890eeb5e` |

This is deliberate:

- `/root/.hermes` is the mount point for the `hermes_data` volume. Anything the image wrote
  there would be hidden the moment the volume is mounted, so the code must not live there.
  The image's `/root/.hermes` is empty: the build installs under `/opt` and deletes its
  throwaway home.
- The build downloads the agent installer to a file and checks its sha256 **before** running
  it. A mismatch fails the build. The installer is never piped from the network into a shell.
  The download retries on a transient failure (`curl -fsSL --retry 5 --retry-all-errors
  --retry-delay 5`), so an HTTP 429 or 5xx from the raw host does not fail the image build,
  `install.sh`, or the bootstrap. The sha256 check still runs on every attempt, before the
  installer executes.
- The WebUI is cloned, checked out at its pin, and asserted with `git rev-parse`; a mismatch
  fails the build. `.git` is then removed, so neither tree carries a checkout fingerprint.
- `/opt/hermes-agent` and `/app` are both root-owned and outside every mount, so they are
  **immutable to the runtime uid** (uid `10001`). The launcher on `PATH` is the install's own
  `/opt/hermes-agent/.hermes/bin/hermes`, also root-owned, plus a root-owned
  `/usr/local/bin/hermes` symlink so `hermes` resolves in every shell, including a login shell
  that rebuilds `PATH` from `/etc/profile`.
- Both trees are byte-compiled at build time by the interpreter that runs them, so the
  runtime uid never writes bytecode. This matters for the WebUI, whose Python can run with
  `-I`, which ignores `PYTHONDONTWRITEBYTECODE`.

### The WebUI is pinned to the `/opt` agent, never the data-volume copy

The WebUI is container PID 1: it hosts every chat and its tools. `bootstrap.py` picks the
Agent directory by trying `HERMES_WEBUI_AGENT_DIR` first, then `$HERMES_HOME/hermes-agent`
(the data volume), and only then `/opt/hermes-agent`. A production volume that still holds
the old `/root/.hermes/hermes-agent` copy therefore wins unless the image pins the agent dir
and its interpreter. The image sets:

- `HERMES_WEBUI_AGENT_DIR=/opt/hermes-agent` — force the code to the pinned tree.
- `HERMES_WEBUI_PYTHON=/opt/hermes-agent/.hermes/venv/bin/python` — a **stable root-owned
  path** created at build time from `/opt/manifest.json` (`discover_launcher_python` looks
  for `<agent_dir>/venv` or `.venv`, which `/opt/hermes-agent` does not have; its venv lives
  under `installs/<key>/venv`). The build fails if the manifest has no venv or the venv has
  no interpreter.
- `HERMES_WEBUI_SERVER_CWD=/root/.hermes/webui` — the server cwd defaults to the agent dir,
  which is now read-only to the runtime uid; this points it at a **runtime-writable** path
  inside the data volume.

The WebUI `CMD` also passes `bootstrap.py --skip-agent-install`, so a missing agent **fails
closed** with "Hermes Agent was not found and auto-install was disabled." instead of
downloading the UNPINNED installer from NousResearch main.

The old data-volume copy **must stay on the Pi** (rollback) until the migration card. The
pinning wins without deleting it.

### Runtime dependency state (the `.leases` file) stays on the volume

The WebUI is pinned to the `/opt` code, but the runtime **dependency state** must still live
on the writable data volume. `pm/environments.py::install_state_dir(project)` resolves to
`dependency_home_root()/installs/<install_key>`, where the root is
`get_default_hermes_root()`: `$HERMES_HOME` when set, otherwise `$HOME/.hermes`. When the
pinned venv is selected at boot (`pm/environments.py::activate_dependencies`), the process
pins that generation by writing `<install_state_dir>/environments/<uuid>/.leases`
(`hermes_cli/runtime_state.py::lease_directory`). The root is pinned to the volume with
`HERMES_HOME=/root/.hermes`, so for the `/opt` install `installs/<install_key>` is
`/root/.hermes/installs/ffad…` — the data volume.

So the image sets `HERMES_HOME=/root/.hermes` (the `hermes_data` mount) explicitly, rather
than leaving it unset or inheriting a value. Setting `HERMES_HOME=/opt/hermes-agent` would
move `.leases` (and the whole generation tree) into the read-only `/opt` tree and break the
runtime uid; pinning it to the volume keeps the lease writable. The supported setting for
this routing is `HERMES_HOME`; the smoke job asserts it is the data volume, alongside the
`docker diff` check that the runtime never writes under `/opt`.

The Hermes PM also writes **install state** into the sealed `/opt` tree — `install-stamp.json`,
`tools/facts.json`, `installs/<key>/facts.json`, and `installs/<key>/pm-runtime` with its
generations. The build wrote those as mode `0600`/`0700`, so the runtime uid could not read
them: every dispatch printed the install-out-of-sync banner, `hermes pm doctor` refused, and the
bundled tools under `tools/` were never put on `PATH`. The image now `chmod -R a+rX`es those
paths at **build** time (state files `0644`, the `pm-runtime` and generation directories `0755`),
so the runtime uid can read them and `hermes pm doctor` runs. A build-time `chmod` adds no write
at runtime, so `docker diff` stays clean. Ownership is untouched — `chmod` only, never `chown` —
so `/opt/hermes-agent` stays root-owned with no group/other write bit, and the immutability
assertions in the `Dockerfile` stay green. The stamp's `distribution` is set to `docker` in the
same step that sets `updateMechanism=external`, which is the value `hermes_cli/steward.py`
expects for a sealed `/opt` tree (`sealed_steward()` otherwise returns `unknown`).

The PM also needs a **packaged runtime marker**. `pm/runtime.py` resolves its own dependency
runtime before anything else: because `/opt/manifest.json` exists, the payload root is `/opt` and
the runtime dir is `/opt/pm-runtime`, and it reads `/opt/pm-runtime/pm-runtime.json` expecting the
two keys `python` and `sitePackages`. The image never wrote that marker, so every PM entry point
raised `InstallError("pm-runtime", "packaged PM runtime is missing or invalid")` and `hermes pm
doctor` refused. The build now generates it from the install state — `pm-runtime/selected.json`
names the live generation, so no generation id is hardcoded — and points `python` at that
generation's interpreter (an absolute path under `/opt`) and `sitePackages` at
`/opt/pm-runtime/site-packages`, a build-time **copy** of the generation's `site-packages`. It must
be a copy and not a symlink: the resolver calls `.resolve()` before it checks containment, so a
symlink into `/opt/hermes-agent` would resolve outside `/opt/pm-runtime` and be rejected. The marker
tree is `chmod a+rX`ed (`pm-runtime.json` `0644`, directories `0755`) and never `chown`ed, so `/opt`
stays root-owned with no group/other write bit and the immutability assertions above stay green;
nothing is written under `/opt` at runtime, so `docker diff` stays clean. A build step then runs
that same resolver as the runtime uid, so an invalid or unreadable marker fails the image build
rather than the deployed agent.

### No runtime dependency installs; the dependency guard

The **state** above lives on the volume, but **code** must not. Hermes' PM installs a missing
optional extra on first use (`pm/extras.py::ensure_import` → `sync_venv`) and commits the new
generation as `installs/<key>/environments/<uuid>/venv` under the same volume state dir, recorded
in `installs/<key>/facts.json`. At every WebUI boot, `server.py` imports `hermes_bootstrap`, whose
`activate_dependencies` puts that **committed** generation's `site-packages` first on `sys.path`.
A volume-committed generation therefore makes PID 1 run Python from `/root/.hermes`, writable by
the runtime uid and kept across image rebuilds. Doctor reports this as "Hermes WebUI (PID 1) is
running code from the data volume" (issue #331).

- `ENV HERMES_DISABLE_LAZY_INSTALLS=1` stops PM from creating such generations. A feature whose
  extra is not in the image reports its install hint instead; add the extra to the image at a pin.
- The image ships the **`[all]` extra** (cron, pty, mcp, uvloop, homeassistant, sms, acp, google,
  web, youtube). That is the extra set the Jarvis volume install carried. The installer's bare
  `pm install` syncs `[all]` by default, with every version taken from the upstream `uv.lock` at
  `HERMES_COMMIT` and hash-verified. A build step runs `hermes/verify-pinned-extras.py` as the
  runtime uid with the payload interpreter. It fails the build unless `[all]` is in the build's
  dependency record and every requirement it expands to is installed inside `/opt/hermes-agent`
  at the version pyproject pins (`==`). The build log then prints `payload venv size: …`.
  Offline fixtures: `python3 hermes/test_verify_pinned_extras.py`. A pin bump re-runs the check
  against the new lock.
- `/usr/local/lib/haven/hermes-dependency-guard.py` (from `hermes/dependency-guard.py`) runs in
  `CMD` before the gateway and the WebUI. It asks PM's own resolver (`committed_venv`) where the
  committed selection points. It **enforces by default**: a selection outside `/opt/hermes-agent`,
  or a resolver error, logs `haven dependency guard: refusing to start: …` and the container exits.
  `HAVEN_HERMES_DEPENDENCY_GUARD=warn` is the only value that lets it start anyway (it logs
  `haven dependency guard: WARNING: …`); unset, empty or any other value enforces. The compose
  overlay passes the variable through from the stack env file, defaulting to `enforce`. The build
  runs the guard in `enforce` mode as the runtime uid, so a pin bump that breaks the resolver fails
  the build. Offline fixtures: `python3 hermes/test_dependency_guard.py`, also run by
  `scripts/check-repo-static.sh webui-pin`.

#### REQUIRED before merging or deploying this image: quarantine data-volume code

The guard and the switch prevent new runtime code; they do not remove existing code. On a host
whose volume already holds a committed generation, the enforcing guard **stops Hermes from
starting**. So every existing host must be quarantined **before** the change that introduced the
guard (#331) merges, because owner merge deploys. Run this on the host as the owner. Set the three
variables to the host's own values; they are not recorded here.

```bash
APP_DIR=/path/to/haven            # the installation directory
ENV_FILE=/path/to/stack.env       # the stack env file install.sh hands to docker compose
HAVEN_DATA_DIR=/path/to/data      # the data root that holds hermes_data/
KEY="$(printf %s /opt/hermes-agent | sha256sum | cut -c1-16)"   # ffad2f5543956651
STATE="$HAVEN_DATA_DIR/hermes_data/installs/$KEY"

# 1. Verified backup (system mode; in user mode run ./backup/backup.sh then ./backup/backup.sh --check).
sudo systemctl start haven-backup-capture.service
systemctl show -p Result haven-backup-capture.service    # must print Result=success
sudo systemctl start haven-backup-check.service
systemctl show -p Result haven-backup-check.service      # must print Result=success

# 2. Stop Hermes.
docker stop hermes-agent

# 3. Record the extras the volume selection carries -- NAMES ONLY, never other contents.
#    No facts.json means nothing is committed on the volume: skip to step 5.
sudo test -f "$STATE/facts.json" && sudo jq -r '.packages.venv.extras // [] | .[]' "$STATE/facts.json"

# 4. Move the selection and its generations, together, OUT of hermes_data. Keep them for rollback.
Q="$HAVEN_DATA_DIR/hermes-quarantine-331-$(date -u +%Y%m%dT%H%M%SZ)"
sudo install -d -m 0700 "$Q"
sudo mv "$STATE/facts.json" "$STATE/environments" "$Q/"

# 5. Recreate Hermes from the current image (no rebuild), then check the guard and Doctor.
cd "$APP_DIR"
docker compose -p haven --env-file "$ENV_FILE" --project-directory "$APP_DIR" \
  -f docker-compose.yml -f openhands/docker-compose.openhands.yml -f hermes/docker-compose.hermes.yml \
  up -d --no-build --force-recreate hermes
docker logs hermes-agent 2>&1 | grep 'haven dependency guard' || echo 'guard: no findings'
./doctor.sh
```

Doctor must show `✓ Hermes WebUI (PID 1) mapped Python paths are under /opt/hermes-agent`.
Confirm that chat history, settings and workspace are intact. Step 3 printing `all`, or nothing,
needs no image change: `[all]` already ships in the image. Any other extra name it prints must be
added to the image at a pin before merge. It must not be reinstalled at runtime.

What to leave alone. `<key>` is the first 16 hex characters of the sha256 of the install path,
so `ffad2f5543956651` is `/opt/hermes-agent`. Any other `installs/<key>/` belongs to another tree.
For example, `8a4017c4cabfe15f` is the old `/root/.hermes/hermes-agent` copy kept for rollback.
Nothing in the image reads those. `installs/<key>/pm-runtime/` (`selected.json`,
`generations/<id>/`) is PM's own helper interpreter, which runs only as a child process and is
never put on an import path. For `/opt` it is never consulted at all: `/opt/manifest.json` makes
PM use the image's root-owned `/opt/pm-runtime`, and a broken `/opt/pm-runtime` raises an error
rather than falling back to the volume. The guard therefore checks only `facts.json`, the
`environments/` it selects, and those are all the quarantine moves.

**Rollback of the quarantine:** `docker stop hermes-agent`, then
`sudo mv "$Q/facts.json" "$Q/environments" "$STATE/"`, then the step-5 `up` command. With the
enforcing image deployed, this only starts if the guard is also set to `warn`, as below.

**Rollback: restore the guard to warn (env override, no rebuild).** If an enforcing guard stops
Hermes on a host that cannot be quarantined yet, add `HAVEN_HERMES_DEPENDENCY_GUARD=warn` to
`$ENV_FILE` and rerun the step-5 `up` command. The container then starts and logs a `WARNING`
instead, so Hermes again runs data-volume code. Remove the line, and recreate the container, as
soon as the quarantine is done.

### Upgrading Hermes or the WebUI

An upgrade is a pull request that changes the pins and re-checks the patch:

1. **Agent:** set `HERMES_COMMIT` in `hermes/Dockerfile` to the new commit and
   `HERMES_INSTALL_SHA256` to the sha256 of
   `https://raw.githubusercontent.com/NousResearch/hermes-agent/<sha>/scripts/install.sh`.
   Confirm `patches/0001-kanban-prompt-body-chars.patch` and
   `patches/0002-haven-managed-scope-dir.patch` still apply at that commit (the build fails if
   the managed-scope patch does not apply to every source copy, or if the runtime uid does not get
   the managed guard).
2. **WebUI:** set `HERMES_WEBUI_COMMIT` to the new commit. The build asserts `git rev-parse`.
   Confirm `patches/webui/0001-haven-agent-guard.patch` still applies (the build fails if it
   does not) and that every agent the WebUI builds still comes from `require_ai_agent_class`.
   Also bump the matching string in the `validate.yml` assertion so the check tracks the pin.
3. Let CI prove it: the `hermes-nonroot-smoke` job (which runs on any pull request touching
   `hermes/` or the workflow, and unconditionally on the weekly schedule and manual dispatch)
   builds the image, runs it as uid `10001`
   with a **decoy** agent on the data volume, and checks PID 1 maps only `/opt/hermes-agent`,
   the decoy was never imported, a login shell resolves `hermes`, and nothing under `/app` or
   `/opt` changed.

`hermes update` run inside the container **no longer applies**: the image tracks a pinned
commit and the install tree is sealed (no `.git`). Update the pin instead.

Runtime tool installs (browsers, extra packages) land under `$HERMES_HOME`, that is the
`hermes_data` volume at `/root/.hermes`, not under the install dir. They are rebuildable
and are excluded from the backup.

### The base image and the build gate

The base image is pinned by digest, not by tag: `FROM python:3.11-slim@sha256:...`
on line 1 of `hermes/Dockerfile`. A moved tag cannot change the image silently; a
base bump is a reviewed line change.

The image also carries `org.hybrid-ai.build-inputs-sha`, the sha256 of the
Dockerfile, `patches/**`, the secret guard and `managed/` (#365), the three pinned ARGs and that
base digest. A deploy
recomputes the same sha and skips `docker compose build` when it matches, so an
unchanged pin costs no rebuild. Change any of those inputs and the next deploy
rebuilds. The gate never records a cause for a mismatch; treat a mismatch as
"the inputs changed on disk" and diff them. Full detail:
[`../docs/TROUBLESHOOTING.md`](../docs/TROUBLESHOOTING.md), "The build phase of a deploy".

---

## Mounts

| Host path | Container path | Mode | Notes |
|---|---|---|---|
| *none (baked into the image)* | `/opt/hermes-agent` | **read-only to the runtime uid** | The pinned Hermes Agent code and its toolchain. Root-owned, outside every mount, so the runtime never writes here. The WebUI is pinned to it with `HERMES_WEBUI_AGENT_DIR`. |
| *none (baked into the image)* | `/etc/hermes`, `/opt/haven/agent-hooks` | **read-only to the runtime uid** | The managed layer and the secret guard (ADR-0010 option B, #365). Root-owned, outside every mount. Changing either means rebuilding the image. |
| *none (baked into the image)* | `/app` | **read-only to the runtime uid** | The pinned Hermes WebUI code (the container PID 1). Root-owned; byte-compiled at build. `.git` is removed, so it carries no checkout fingerprint. |
| `${HAVEN_DATA_DIR}/hermes_data` | `/root/.hermes` | read-write | Persistent memory, SQLite state, FTS5 indexes and acquired skills. With the default layout this is `./hermes_data` under the deployment directory — see the gaps below. The image's own `/root/.hermes` is empty; the code is not stored here. |
| `${HAVEN_DATA_DIR}/hermes_data/workspace` | `/root/workspace` | read-write | Persistent WebUI workspace; the same host folder the container also sees at `/root/.hermes/workspace`. |
| `${OPENHANDS_WORKSPACE}` | `/workspace` | **read-only** | The OpenHands clone. Read-only so Hermes can read code without editing it. |
| `${OPENHANDS_WORKSPACE}` | `/agent-repo` | **read-only** | The same clone again, under a name that makes its purpose explicit: the read-only view of the OpenHands working clone. Writes here fail inside the container. |
| `${AGENT_REPOS_DIR}` | `/agent-repos` | **read-only** | The agent repo reference tree: one read-only clone of every non-fork repo you own, each on its own default branch, built by `scripts/sync-agent-repos.sh`. Defaults to `${HOME}/hybrid-ai-repos` when unset. |

`${OPENHANDS_WORKSPACE}` is required. If it is unset, compose fails loudly with:

```
error while interpolating services.hermes.volumes... required variable OPENHANDS_WORKSPACE is missing a value: OPENHANDS_WORKSPACE must be set - run ./install.sh
```

The clone must never be the deployment directory. `scripts/setup-agent-workspace.sh` refuses
to create or use a workspace that is, or is inside, the deployment directory, so `.env` and
the log files stay out of reach of the read-only mount.

There is **no Docker socket** in this container. Hermes cannot start, stop, or inspect other
containers.

---

## The read-only agent repo reference tree (`/agent-repos`)

The OpenHands clone at `/workspace` and `/agent-repo` is a single repository, left on whatever
`ai/*` branch OpenHands last used. Hermes often needs a stable view of **all** your
repositories, each on its default branch, so a second, separate tree is mounted read-only at
`/agent-repos`.

`scripts/sync-agent-repos.sh` builds and maintains that tree under `AGENT_REPOS_DIR`
(default `${HOME}/hybrid-ai-repos`):

- It lists your repos through the public GitHub REST API
  (`GET /users/<owner>/repos?type=owner&per_page=100`) and keeps only non-fork repos owned by
  the account. **Forks are never copied.** No token is sent.
- Private repos the unauthenticated API cannot see are named in an optional local manifest,
  `agent-repos.local` (gitignored). Each line is `OWNER/NAME` to include, or `-OWNER/NAME` to
  exclude; `#` comments and blank lines are ignored.
- Missing repos are cloned on their default branch (`--single-branch`, no tags, no submodules,
  git hooks disabled, LFS smudge skipped, symlinks disabled). Existing repos fast-forward only;
  a dirty tree is skipped with a warning, never hard-reset. Before any fetch it refuses a clone
  whose git config embeds a credential in a remote URL. A tree that already contains a symlink
  is skipped as `skipped:symlinks` and left untouched.
- It takes an `flock` so two runs cannot collide, and it is idempotent, reads no credentials,
  and writes only under `AGENT_REPOS_DIR`.
- It **refuses** a target that is, is inside, or contains any protected tree —
  `HAVEN_APP_DIR`, `HAVEN_DATA_DIR`, `HAVEN_LOG_DIR`,
  `HAVEN_WORK_DIR`, the directory the env file lives in, `OPENHANDS_WORKSPACE`
  or `BACKUP_CONF_DIR` — so mounting it read-only cannot expose the env file, the
  logs, or the backup credentials.

### Inventory and verification

Each run writes `${AGENT_REPOS_DIR}/INVENTORY.md` atomically. The file holds the run time
(UTC), a totals line, and one row per repository:

| Repository | Default branch | HEAD | Status | Last sync (UTC) |
| --- | --- | --- | --- | --- |

Status is exactly one of `cloned`, `updated`, `up-to-date`, `skipped:<reason>`, `error`, or
`stale` (present on disk but no longer in the inventory; left in place, never deleted). No URL
appears anywhere in the file.

Two flags read the tree without changing it:

```bash
./scripts/sync-agent-repos.sh --dry-run   # list the planned action per repo; writes nothing
./scripts/sync-agent-repos.sh --check     # offline; verify INVENTORY.md against the tree
```

`--dry-run` lists the API and manifest inventories and the action each repo would get (clone,
update, or a skip reason). It does no clone, no fetch, and writes no file.

`--check` uses no network. It reads `INVENTORY.md`, then confirms every listed directory exists
and its HEAD still matches. Exit codes: `0` ok; `1` the inventory is older than
`AGENT_REPOS_MAX_AGE_HOURS` (default 48) or a skipped row exists; `2` a directory is missing, a
HEAD does not match, or the inventory is missing or unreadable. `doctor.sh` runs this check and
warns (never fails) when it is not `0`.

A normal run exits `0` when all is well, `1` when anything was skipped or is stale, and `2` on
any error.

`install.sh` runs it near the start of every deploy, before it loads `.env`, and its failure is
a warning (not a stop). To refresh on a schedule, install a timer **by hand**. A daily systemd
timer:

```ini
# ~/.config/systemd/user/sync-agent-repos.service
[Unit]
Description=Sync the Hermes agent repo reference tree

[Service]
Type=oneshot
WorkingDirectory=%h/hybrid-ai
ExecStart=%h/hybrid-ai/scripts/sync-agent-repos.sh
```

```ini
# ~/.config/systemd/user/sync-agent-repos.timer
[Unit]
Description=Daily sync of the Hermes agent repo reference tree

[Timer]
OnCalendar=daily
Persistent=true

[Install]
WantedBy=timers.target
```

Enable it with `systemctl --user enable --now sync-agent-repos.timer` and, to run it with the
user logged out, `sudo loginctl enable-linger "$USER"`. Or a crontab line:

```cron
17 4 * * * cd "$HOME/hybrid-ai" && ./scripts/sync-agent-repos.sh >> install.log 2>&1
```

---

## Networks

| Network | Defined in | Members | Why |
|---|---|---|---|
| `hybrid-ai` (the compose default) | `docker-compose.yml` | every service | Normal service-to-service traffic. |
| `coder-net` (`internal: true`) | `docker-compose.yml` | `hermes` and `openhands` only | Hermes reaches the OpenHands API at `http://openhands:3000` by service name. |

`coder-net` is `internal: true`: Docker gives it no route off the host. A container on it can
reach the other members, and nothing else — no LAN, no internet, no published host ports. It
adds no host port binds. `doctor.sh` checks that `coder-net` is internal and that it carries
exactly `hermes-agent` and `hybrid-ai-openhands`.

---

## Ports

| Variable | Default | Container port | Host bind | Reached by |
|---|---|---|---|---|
| `HERMES_PORT` | `8501` | `8501` | `8501` on **all interfaces** | browser, LAN + tailnet |
| `HERMES_API_PORT` | `8642` | `8642` | `8642` on **all interfaces** | browser, LAN + tailnet |

The container listens on `0.0.0.0` (`--host 0.0.0.0`), and the host binds are published on
every interface. See the gaps below.

---

## Processes

| Process | Role | Started by |
|---|---|---|
| WebUI (`bootstrap.py`) | The container main process, PID 1: serves the Hermes WebUI. | The image `CMD` |
| Hermes gateway / kanban dispatcher | A background process in the same container: drains the kanban queue. | The image `CMD` |

Both are started by the **image `CMD`** in `hermes/Dockerfile`. The compose overlay no
longer sets a `command:`, so the `CMD` is the single start command: it starts the gateway
in the background, then `exec`s `bootstrap.py` as PID 1. The port is positional
(`bootstrap.py` takes the port as an argument; it has no `--port` flag).

Keeping the start command in one place is deliberate: an image `CMD` that production never
ran (because compose overrode it) is exactly how the `--port` bug reached the Pi. The
`validate` workflow and the `hermes-nonroot-smoke` job both assert against
`hermes/Dockerfile`. The smoke job runs whenever a pull request touches `hermes/` or the
workflow (and unconditionally on the weekly schedule and manual dispatch).

The gateway runs as the **default** profile, pinned with `-p default`
(`hermes -p default gateway run --replace`). This is load-bearing: a sticky named
active profile stored in the bind-mounted `hermes_data/` (mounted at
`/root/.hermes/active_profile`) would otherwise capture a bare `hermes gateway run`
and be refused with `Profile '<name>' does not get a gateway of its own`. There is
only one gateway per host, and it is owned by the default profile. Pinning
`-p default` in the `CMD` makes the gateway start after every container
create/recreate regardless of the sticky active profile.

Check the gateway with `./doctor.sh`, or by hand with a read-only probe:

```bash
docker top hermes-agent        # look for a "gateway run" process
```

A crashed gateway is **not** restarted until the container restarts. Nothing supervises the
background job, so a gateway that exits stays down while the WebUI keeps serving. Recreate the
container to bring it back.

The `--replace` flag keeps it to one gateway run instance across container restarts.

---

## Agent hooks: the `pre_tool_call` secret guard

`hermes/agent-hooks/secret-guard.py` is tracked source. It is a `pre_tool_call` hook that inspects
every tool call before the runtime runs it: it blocks calls that name secret material, that dump the
process environment, or that harvest secrets through a shell reader, and it escalates
persistence/control-plane changes to a human. It fails closed — an unrecognised payload is a block
(exit 2), never an allow. See [`../SECURITY.md`](../SECURITY.md) for the rule list.

Nothing declared it before this change, so it never ran: the file was on the host untracked, mode
0644, registered by no profile. Two things make it real.

**1. `install.sh` STEP 9a-3 installs and declares it.** For EVERY profile directory present under
`$HAVEN_HERMES_DATA_DIR/profiles`:

```bash
# place the guard executable (the runtime executes it; 0644 is dead weight)
install -m 0755 hermes/agent-hooks/secret-guard.py \
  "$HAVEN_HERMES_DATA_DIR/profiles/<profile>/agent-hooks/secret-guard.py"

# declare it through the supported path -- there is no `hermes hooks add` verb
hermes -p <profile> config get hooks.pre_tool_call --json     # read the current list
hermes -p <profile> config set hooks.pre_tool_call '<full list>'   # append, then write back
```

Two transports are resolved once, before the profile loop:

- **Host CLI.** A `hermes` binary on the host PATH is run directly with
  `HERMES_HOME=$HAVEN_HERMES_DATA_DIR`, so it reads the bind-mounted tree.
- **Container.** With no host CLI, `install.sh` uses `docker exec` into the running `hermes-agent`
  container. It checks `docker inspect -f '{{.State.Running}}' hermes-agent` for `true`, then issues
  the same two calls through the absolute in-container CLI path:

  ```bash
  docker exec hermes-agent /opt/hermes-agent/.hermes/bin/hermes -p <profile> config get hooks.pre_tool_call --json
  docker exec hermes-agent /opt/hermes-agent/.hermes/bin/hermes -p <profile> config set hooks.pre_tool_call '<full list>'
  ```

  No host `HERMES_HOME` or `HAVEN_HERMES_DATA_DIR` is passed into the container: the container
  already has `/root/.hermes` as its profile root, and that is the same bind mount. The guard file is
  still written on the host at `profiles/<p>/agent-hooks/secret-guard.py`, which the container sees
  through the mount.

With neither transport the step warns and records `reason=hermes_missing`, and the rest of the deploy
continues.

**Fresh-boot ordering.** STEP 9a-3 runs before `docker compose up`, so on a bare device the container
does not exist yet and only the skip is possible there. The skip sets an internal retry flag, and
`install.sh` calls the same function once more immediately after `stack_started` (before STEP 9b), when
the `hermes-agent` container is running. That retry is a no-op when the first call already had a
transport, so a redeploy does not repeat the work.

`hermes config set` on `hooks.pre_tool_call` REPLACES the list, so the step reads the current value
first, no-ops when the guard is already declared, and otherwise appends its entry and writes the whole
list back. The exact exit-1 diagnostic `Config key not set: hooks.pre_tool_call` is treated as
an empty list; other CLI errors, invalid JSON and non-list values refuse the write. Raw CLI
output is not logged. A peer hook is never dropped. The written shape:

```yaml
hooks:
  pre_tool_call:
    - command: /root/.hermes/profiles/<profile>/agent-hooks/secret-guard.py
      matcher: '.*'
      timeout: 10
      fail_closed: true
```

The `command` is the CONTAINER path because that is what the runtime executes. `hermes_data` is
bind-mounted at `/root/.hermes` (`hermes/docker-compose.hermes.yml`), so both transports address the
same tree and `config.yaml` is never hand-edited.

The step is idempotent by content over BOTH transports: a file whose bytes and mode already match is
not rewritten, because the consent allowlist records the script's mtime and a needless rewrite would
silently invalidate the owner's approval. A second run installs nothing, writes no config (it issues
`config get` only) and leaves the tree byte-identical. Where it cannot run — no transport, no profiles
directory, an unreadable or non-list `hooks.pre_tool_call` — it warns, records an event
(`secret_guard_hook_<reason>`) and returns 0. It never calls `sudo` and never changes `install.sh`'s
exit status. On a host with no profiles yet the step skips cleanly.

**2. The owner grants consent, per profile.** A hook does not run until it is allowlisted. Consent
lives in `~/.hermes/shell-hooks-allowlist.json`, one entry per (event, command) with the script's
mtime. Check what is declared:

```bash
hermes -p <profile> hooks list
```

Then grant it by a deliberate act — either approve at the TTY prompt on the next run, or accept for one
run only:

```bash
HERMES_ACCEPT_HOOKS=1 hermes -p <profile> ...      # one run; or pass --accept-hooks
```

An unconsented hook is SKIPPED, and the runtime logs a visible warning:

```
shell hook for <event> (<command>) not allowlisted - skipped. Use --accept-hooks / HERMES_ACCEPT_HOOKS=1 / hooks_auto_accept: true, or approve at the TTY prompt next run.
```

`hooks_auto_accept: true` is never set here. Silent blanket trust would defeat the consent model. After
a grant, `hermes -p <profile> hooks test pre_tool_call` exercises it against a synthetic payload and
`hermes -p <profile> hooks doctor` reports its state. Diagnosing a skipped hook is covered in
[`../docs/TROUBLESHOOTING.md`](../docs/TROUBLESHOOTING.md).

### Post-deployment security acceptance

Source tests and installed executable files do not establish runtime enforcement. After deployment, the production operator must verify **each of the six
profiles**, using the running container's configured non-root identity and pinned CLI
`/opt/hermes-agent/.hermes/bin/hermes` (via `docker exec`, without `--user root`):

1. Record the full deployed SHA and installed guard/source parity. Check the guard and its
   directory remain root-owned, mode 0755, and unwritable by the runtime account.
2. Run `-p <profile> config get hooks.pre_tool_call --json` and `-p <profile> hooks list`.
   Confirm exactly one guard with the profile-specific container path, matcher `.*`, timeout
   10 and `fail_closed: true`; confirm existing peer hooks survived. Do not publish config
   payloads or peer commands. A file on disk or a declaration alone is insufficient.
3. Review the declared hooks and deliberately grant consent for each profile at the supported
   TTY prompt (for example `docker exec -it hermes-agent <cli> -p <profile> ...`). A one-run
   acceptance flag is an explicit operator choice and does not prove persistent consent.
   Never add a global auto-accept setting or edit the allowlist to bypass consent. Check
   `hooks list` and `hooks doctor` for the installed version's consent status; stale script
   mtime or an unallowlisted/skipped guard leaves acceptance **NOT VERIFIED**.
4. Without acceptance overrides, use the supported `hooks test pre_tool_call` path with the
   synthetic terminal/`printenv` payload shown in the offline test header. Confirm the
   declared guard actually executes and returns `block`, rather than being skipped. Test
   a benign synthetic tool request and confirm it is allowed. Use no real secret payloads.
   Also exercise a harmless synthetic secret-read request through the normal agent tool
   path and verify denial before execution, with no credential read or disclosure. Directly
   executing `secret-guard.py` proves only script behavior, not consent or runtime wiring.
5. Record sanitized per-profile declaration, consent and enforcement outcomes, tested SHA,
   time, runtime identity and whether the check used a fresh session. Keep raw config,
   allowlist and logs private. Any skipped/missing/failed control remains open under runtime
   acceptance; successful CI does not convert it to PASS.

As part of that operator verification, confirm OpenHands workspace maintenance
uses the configured Haven uid for Git while deployment remains root-run. A dirty workspace
must report refresh skipped, retain tracked edits and untracked entries byte-for-byte, and
retain ownership. Verify Git still rejects an unrelated foreign-owned repository, with no
new safe-directory exception. Reuse existing doctor/deployment evidence for unchanged
controls; do not rerun identity migration or worker tests for these repairs. Rollback is a
reviewed source revert through the owner-merge deployment workflow; reverting these fixes restores
the two defects and cannot establish security acceptance.

## Environment variables

Referenced by name only; values live in `.env`, which is gitignored.

| Name | Read by | Purpose |
|---|---|---|
| `HAVEN_HERMES_HOME_DIR` | `backup/backup.sh`, `backup/restore.sh`, `scripts/lib/haven-env.sh` | The per-user Hermes home the system-mode backup captures. Default `$HOME/.hermes`; the host bootstrap sets it to `/var/lib/hybrid-ai/hermes-home`, created empty and owned by the `hybrid-ai` account. |
| `OPENHANDS_WORKSPACE` | `docker-compose.hermes.yml` | Host path mounted at `/workspace` and `/agent-repo`. Required. |
| `AGENT_REPOS_DIR` | `docker-compose.hermes.yml`, `scripts/sync-agent-repos.sh` | Host path of the agent repo reference tree, mounted at `/agent-repos` read-only. Defaults to `${HOME}/hybrid-ai-repos` when unset. |
| `AGENT_REPOS_OWNER` | `scripts/sync-agent-repos.sh` | Account whose owned, non-fork repos are inventoried. Blank means: derive it from the owner in this clone's git origin URL. |
| `AGENT_REPOS_MANIFEST` | `scripts/sync-agent-repos.sh` | Optional local manifest of private repos. Blank means `./agent-repos.local`. |
| `AGENT_REPOS_MAX_AGE_HOURS` | `scripts/sync-agent-repos.sh` | Freshness window, in hours, for `--check` (default 48). Older than this reports the tree stale. |
| `HERMES_PORT` | `docker-compose.hermes.yml` | Host port for the WebUI. |
| `HERMES_API_PORT` | `docker-compose.hermes.yml` | Host port for the API. |
| `HERMES_COMMIT` | `hermes/Dockerfile` (build arg) | The pinned Hermes Agent commit the image installs from. Bump only with a re-checked patch and a new installer sha256. |
| `HERMES_INSTALL_SHA256` | `hermes/Dockerfile` (build arg) | sha256 of the pinned installer script. The build fails on mismatch. |
| `HERMES_INSTALL_DIR` | `hermes/Dockerfile` (build arg) | Where the pinned code installs. Default `/opt/hermes-agent`, outside every mount. |
| `HERMES_WEBUI_COMMIT` | `hermes/Dockerfile` (build arg) | The pinned Hermes WebUI commit the image clones into `/app`. The build asserts `git rev-parse`. |
| `HERMES_WEBUI_AGENT_DIR` | image `ENV` | Forces the WebUI agent dir to `/opt/hermes-agent`, ahead of the data-volume copy. |
| `HERMES_WEBUI_PYTHON` | image `ENV` | Forces the WebUI interpreter to the stable root-owned `/opt/hermes-agent/.hermes/venv/bin/python`. |
| `HERMES_WEBUI_SERVER_CWD` | image `ENV` | The server's working directory; a runtime-writable path (`/root/.hermes/webui`) in the data volume, since the agent dir is read-only to the runtime uid. |
| `HERMES_WEBUI_DISABLE_LOCAL_VENV` | image `ENV` | `1` makes bootstrap fail closed instead of creating `/app/.venv` at runtime (a write into the read-only WebUI tree) when the pinned interpreter cannot import both the WebUI deps and the Agent. |
| `HERMES_DISABLE_LAZY_INSTALLS` | image `ENV` | `1` stops Hermes' PM from installing optional extras at runtime into a dependency generation on the data volume, which boot would then load as code (#331). |
| `HAVEN_HERMES_DEPENDENCY_GUARD` | `hermes/docker-compose.hermes.yml` → `hermes/dependency-guard.py` (image `CMD`) | Default `enforce`: Hermes refuses to start when the committed dependency selection is outside `/opt/hermes-agent`. `warn` is a rollback-only override that logs and starts. Any other value enforces. |
| `HERMES_HOME` | image `ENV` | Pins runtime dependency state (incl. the venv generation `.leases`) to the data volume `/root/.hermes`. Must never be `/opt/hermes-agent`, which is read-only to the runtime uid. |
| `HAVEN_UID` | `docker-compose.hermes.yml`, `docker-compose.yml` (status `user:`), `openhands/docker-compose.openhands.yml` (`SANDBOX_USER_ID`), `hermes/Dockerfile`, `install.sh`, `doctor.sh` | Dedicated non-root uid. Drives the Hermes container uid, the status-container `user:`, and the OpenHands sandbox uid, so the whole stack runs as that account. Unset keeps today's behaviour: the login account's uid. Set by the account migration. |
| `HAVEN_GID` | `docker-compose.hermes.yml`, `hermes/Dockerfile`, `install.sh` | Group id matching `HAVEN_UID`. Unset keeps the login account's gid. |
| `HAVEN_DATA_DIR` | `docker-compose.yml`, `hermes/docker-compose.hermes.yml`, `scripts/lib/haven-env.sh` | Host data root. `hermes_data/`, `webui_data/` and `ollama_data/` live under it, names unchanged. The helper default is the repo directory; the compose bind source is fail-closed (`${HAVEN_DATA_DIR:?HAVEN_DATA_DIR must be set - run ./install.sh}/hermes_data`), so compose refuses to parse unless the installer has exported it. |
| `OPENROUTER_API_KEY` | container env, and each profile's own `.env` | Model provider for agent work. Each board-running profile (default, builder, reviewer) also needs `OPENROUTER_API_KEY` in its own profile `.env` under `hermes_data/` (e.g. `hermes_data/.env`, `hermes_data/profiles/builder/.env`, `hermes_data/profiles/reviewer/.env`); a profile without it stalls its board. |
| `LOCAL_DOMAIN` | container env | Used for local subdomain routing. |
| `HERMES_DATA_DIR` | `.env.example` only | Documented as the memory directory; the overlay now binds `${HAVEN_DATA_DIR:?HAVEN_DATA_DIR must be set - run ./install.sh}/hermes_data`. |

---

## Credentials: `BUILDER_GITHUB_TOKEN`

`BUILDER_GITHUB_TOKEN` is the GitHub credential the builder uses to push `ai/*` branches and
open pull requests. It is supplied to the builder/Hermes agent by name through the builder
agent environment only. It is not read from the deployment `.env` and not set by
`docker-compose.hermes.yml`. Its value is never placed in the deployment `.env`, in
`.env.example`, in the OpenHands sandbox, on the command line (argv), in a URL, in a commit, or
in any tracked file. It is separate from the read-only OpenHands token (see
[`../SECURITY.md`](../SECURITY.md#github-credential-separation)).

Create it as a fine-grained personal access token with:

- **Repository access:** Only select repositories: `hybrid-ai`, `shared-actions`, `runpod-hybrid-worker`.
- **Contents:** Read and write.
- **Pull requests:** Read and write.
- **Metadata:** Read-only.
- **Workflows:** Read and write.
- **Not granted:** no Administration, no organization scope.

The token can push changes under `.github/workflows/`, so workflow changes reach `main` only
through a reviewed pull request. The builder pushes only `ai/*` branches, and only after
independent review. The written reason for the Workflows permission and the compensating controls
are recorded in
[`../SECURITY.md`](../SECURITY.md#github-credential-separation).

---

## Credentials: the WebUI dashboard login

The Hermes WebUI dashboard can be gated with HTTP basic auth. When it is, the
credential lives in the **default profile's** `config.yaml`,
`dashboard.basic_auth`, as `username` plus `password_hash` (or a legacy
plaintext `password`). Nothing in `.env` holds it, so it is not rotated with the
stack secrets.

Change it with [`../scripts/reset-passwords.sh`](../scripts/reset-passwords.sh)
on the host. It computes the hash inside the running `hermes-agent` container
with Hermes's own `plugins.dashboard_auth.basic.hash_password`, backs the config
up at mode 0600, rewrites only the `password_hash` member, removes a sibling
plaintext `password` member, and proves by parsing that only those two keys
changed. `username` and `secret` stay byte-identical.

The script preserves the enabled state: with no `basic_auth` block it changes
nothing and reports `Hermes dashboard password not configured — skipped (not
enabling)`. It also refuses when any `HERMES_DASHBOARD_BASIC_AUTH_*` variable is
set in the container environment, because that overrides the file.

A config edit takes effect at the next WebUI start, and `docker restart
hermes-agent` also restarts the gateway, killing every running kanban worker.
The script therefore prints `docker restart hermes-agent` instead of running it
unless you confirm interactively or pass `--restart-hermes`.

---

## Reaching OpenHands from Hermes

Over `coder-net`, from inside the `hermes-agent` container, the OpenHands API answers at:

```
http://openhands:3000
```

**Can a job be created and followed to completion with only that URL?**

Yes. Creating a job and following it — status, event stream and per-file diff — are all served
by the OpenHands app REST API at `http://openhands:3000` over `coder-net`:

- **Creating a job** against the OpenHands API over `http://openhands:3000` works: it is a
  REST call to the app server, which is the member of `coder-net`. The start-tasks route
  creates the job.
- **Following a job** uses the same app API: `GET /api/v1/app-conversations` lists the
  conversations, the start-tasks route reports their status, and `events/search` streams the
  events and per-file diff. The builder follows a whole run this way, reading it from inside
  the `hermes-agent` container. The sandbox agent-server is not needed for this.

The sandbox agent-server host port is published by the sandbox on the host and is **not**
reachable from the Hermes container. It is not needed to follow a job.

No route, bind, or network was added, and none is needed. Any change to narrow the sandbox
ports belongs to a later phase.

---

## Pre-existing gaps (flagged, not fixed here)

These are existing properties of the service, recorded so they are not mistaken for
something this change introduced. They are addressed in a later phase.

| Gap | Detail | Why it is not fixed here |
|---|---|---|
| Hermes ports bind all interfaces | `8501` and `8642` are published on `0.0.0.0`, so anyone on the LAN or tailnet can reach them. | Narrowing the binds is out of scope; this change adds no binds and does not widen any. |
| Hermes mounts the deployment directory read-write | `./hermes_data` is a subdirectory of the deployment directory, mounted read-write at `/root/.hermes`. | The memory store must be writable; relocating it is a later phase. |
| Hermes runs as root | **Fixed in the image.** `hermes/Dockerfile` creates a dedicated `hermes` group/user and ends with `USER ${HAVEN_UID}:${HAVEN_GID}` (default `10001`); the compose overlay passes the ids through from `.env`, sets `user:`, and pins `no-new-privileges`. A host keeps the legacy uid 0 until the account migration sets `HAVEN_UID`. | Merging needs no admin action: unset keeps uid 0. |
| OpenHands sandbox ports publish on all interfaces | Sandboxes created by OpenHands publish their agent-server port on the host. Adjacent to this service, not part of it. | Later phase. |

---

## Validation note

The checks in this change ran without recreating containers (Docker was not running in the
build sandbox and no `.env` exists there). The compose configuration was validated by parsing
it, and `doctor.sh` was syntax-checked. The post-recreate checks — `docker network inspect
coder-net` showing exactly two members, a write test against `/agent-repo` failing, a request
from Hermes to `http://openhands:3000` succeeding, and `./doctor.sh` green — were **not**
run here; run them on the Pi after `./install.sh`.

The CLI-tooling and PM install-state change is also a build-only edit; the image was not built
here. Verify after merge on the Pi: a plain dispatch prints no install-out-of-sync banner,
`hermes pm doctor` exits `0`, the bundled `ffmpeg`, `node`, `npm` and `rg` resolve for Hermes
children, `scripts/test-backup.sh` runs to completion, and
`command -v sqlite3 jq rsync restic` all resolve inside the container.

---

## Related documentation

- [`../openhands/README.md`](../openhands/README.md) — the OpenHands service, its workspace
  clone, and the shared `coder-net` network.
- [`../SECURITY.md`](../SECURITY.md) — the `172.17.0.1` webhook exception and the read-only
  mount.
- [`../README.md`](../README.md) — architecture, networks and ports.
