# `hermes/` — the Hermes Agent image

Hermes Agent is a persistent memory and skill orchestration engine. This directory holds its
image source. Hermes runs **per persona**: `persona-apps/hermes/compose.yml` builds this image
for each persona that declares the `hermes` app, in that persona's own project, network and
storage. See [`../persona-apps/GUIDE.md`](../persona-apps/GUIDE.md).

The single shared `hermes-agent` service is retired
([ADR-0003](../docs/haven/adr/0003-ciso-persona.md), #565). No deploy deletes its old data in
`hermes_data/`; the backup copies it while it exists.

| File | Purpose |
|---|---|
| `Dockerfile` | Builds the image: a pinned Hermes Agent install plus the Hermes WebUI |
| `patches/0001-kanban-prompt-body-chars.patch` | The one local patch the build applies to the pinned Hermes checkout |
| `patches/webui/0001-haven-agent-guard.patch` | The local patch the build applies to the pinned WebUI checkout: every WebUI-built agent registers the declared `pre_tool_call` hooks for its profile (and refuses to start if one is not registered) and is capped to the effective `platform_toolsets.cli` (#401). It adds the image's capability servers the profile allows, because the WebUI does not read the managed layer for its tool list (#602) |
| `test_webui_agent_guard.py` | Offline fixtures for that patch, read from the patch itself |
| `matrix/`, `test_matrix_lock.py` | Hashed lock files, their build check and offline fixtures for the [optional Matrix libraries](#optional-matrix-libraries-off) (#630) |
| `capabilities/` | Reviewed local MCP servers a Hermes image can carry, none by default (#602, [capabilities/README.md](capabilities/README.md)) |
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
(`<persona>_data/persona/profiles/<profile>/.env`); that value is an owner-supplied secret entered through a
masked prompt and is never baked into the image or any tracked file. With no token the gate fails
closed ("GitHub acceptance evidence unavailable"), which is the intended behaviour. Key names
only are documented here; see [`../SECURITY.md`](../SECURITY.md#github-credential-separation) and
[`../docs/TROUBLESHOOTING.md`](../docs/TROUBLESHOOTING.md).

## Optional Matrix libraries (off)

`HAVEN_MATRIX=on` at build time adds the libraries for the Matrix adapter, `libolm` included
([ADR-0015](../docs/haven/adr/0015-matrix-chat.md)). The default is empty and any other value fails the build.
Only the persona launcher passes it, for a
persona with an account ([below](#starting-a-personas-hermes-with-matrix)). The nine packages install from the hashed files in `matrix/`,
copied from Hermes' `uv.lock` and checked against it during the build; a Hermes pin bump updates them.
`python-olm` is compiled during that build, and nothing is downloaded at start.

The same layer applies `patches/0003-haven-matrix-guard.patch` and installs `matrix/haven_guard.py` beside every
copy of the adapter. Without the layer the adapter is untouched. With it:

- Nothing is sent unless the server says, right then, that the approved room is encrypted. Messages and files
  are always encrypted. Plain-text delivery, reactions and room creation are off.
- Each Hermes profile reads its own credentials from `platforms/matrix/store/` under its home (#631):
  `access-token`, `profile` (that profile's name) and `recovery-key` (written at first start). Each must be a
  file of its own with mode `0600`, reached through no link. A token, recovery key or password from the
  environment or configuration is never used, so a profile without these files has no Matrix. A renamed profile
  stops. A change to the files takes effect at the next connect.
- It needs `MATRIX_E2EE_MODE=required`, exactly one `MATRIX_ALLOWED_USERS` (the owner) and exactly one
  `MATRIX_ALLOWED_ROOMS`. Other rooms and invites are ignored.
- It answers only events it decrypted itself, from an owner device signed by the pinned identity. Keys go to
  those devices only, and a new session starts when that set changes. Approvals are typed (`!approve`, since
  clients keep `/` for their own commands), and plugin Matrix handlers are not attached.
- `python haven_guard.py new-code <persona data>/platforms/matrix/haven` prints a one-time code (10 minutes,
  5 tries) and forgets any earlier pin. The owner sends it from a verified session in the encrypted room.
  If the owner's identity changes, the chat stops until a new code is used.
- `platforms/matrix/haven/files.txt` lists the media ID of every file the persona sent or decrypted in the
  room, for deleting the persona (#631). A file in an event it could not decrypt is not listed.

The persona's own processes can write its data, so the pin and file list are not protected from the persona.

## Starting a persona's Hermes with Matrix

`persona-hermes.sh` reads `/etc/haven/matrix/profiles.json` (root-only). A persona named there is built from
`persona-apps/hermes/matrix.yml` too, with the libraries, as the image `haven-persona-<persona>-hermes-matrix`;
every other persona builds as before. If the record cannot be read or is not root's alone, the launcher warns
and keeps the variant the persona already has an image for.

`scripts/persona-matrix-hermes.py` (root, under `/run/haven-persona-apply.lock`) is what the connect command
uses after it has rebuilt (`reconcile`) and written a profile's files:

| Command | Does |
| --- | --- |
| `apply PERSONA PROFILE` | For `default`, or a profile the gateway does not serve, restarts the persona's Hermes, which interrupts its chats and tasks. Otherwise waits for the gateway's rescan, then runs `hermes -p PROFILE gateway restart`. A parked profile is not started |
| `plan PERSONA PROFILE` | `restart`, `rescan`, `parked` or `missing`, so the caller can ask before interrupting |
| `check PERSONA PROFILE` | `syncing`, `not-syncing`, `not-connected`, `unserved`, `down` (no gateway), `stopped`, `parked`, `missing` or `unknown` |

`syncing` means the gateway reports the account connected and it synced in the last 90 seconds. The check reads
no token, message or key. It is the persona's own report: the persona could fake it.

---

## Both code trees are pinned in the image, outside the data volume

Neither the Hermes Agent code nor the WebUI code is stored in the data volume. The image
builds **two** pinned trees, both root-owned and outside every mount:

| Tree | Path | Pin |
|---|---|---|
| Hermes Agent | `/opt/hermes-agent` | `HERMES_COMMIT=3d0a61ac94e1181985177fdd975c4efeb478e9b7`, plus the local patches in `patches/` |
| Hermes WebUI | `/app` | `HERMES_WEBUI_COMMIT=1e2e4dde6520e5d96bb5b20dfb2f65aa890eeb5e` |

This is deliberate:

- `/root/.hermes` is the mount point for the persona's data volume. Anything the image wrote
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

So the image sets `HERMES_HOME=/root/.hermes` (the persona's data mount) explicitly, rather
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
  `haven dependency guard: WARNING: …`); unset, empty or any other value enforces. The build
  runs the guard in `enforce` mode as the runtime uid, so a pin bump that breaks the resolver fails
  the build. Offline fixtures: `python3 hermes/test_dependency_guard.py`, also run by
  `scripts/check-repo-static.sh webui-pin`.

A persona whose volume holds a committed generation from before #331 does not start under the
enforcing guard. Move `installs/<key>/facts.json` and `installs/<key>/environments` out of its
`persona/` directory and recreate its container, where `<key>` is the first 16 hex characters of
`printf %s /opt/hermes-agent | sha256sum`. Keep the moved files for rollback.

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
persona's private directory at `/root/.hermes`, not under the install dir. They are rebuildable
and are excluded from the backup.

### The base image and rebuilds

The base image is pinned by digest, not by tag: `FROM python:3.11-slim@sha256:...`
on line 1 of `hermes/Dockerfile`. A moved tag cannot change the image silently; a
base bump is a reviewed line change.

A persona reconcile runs `docker compose up --build`, so Docker's layer cache rebuilds the
image when the Dockerfile, a patch, the secret guard, `managed/` or the base digest changes,
and not otherwise.

---

## Mounts

| Host path | Container path | Mode | Notes |
|---|---|---|---|
| *none (baked into the image)* | `/opt/hermes-agent` | **read-only to the runtime uid** | The pinned Hermes Agent code and its toolchain. Root-owned, outside every mount, so the runtime never writes here. The WebUI is pinned to it with `HERMES_WEBUI_AGENT_DIR`. |
| *none (baked into the image)* | `/etc/hermes`, `/opt/haven/agent-hooks` | **read-only to the runtime uid** | The managed layer and the secret guard (ADR-0010 option B, #365). Root-owned, outside every mount. Changing either means rebuilding the image. |
| *none (baked into the image)* | `/app` | **read-only to the runtime uid** | The pinned Hermes WebUI code (the container PID 1). Root-owned; byte-compiled at build. `.git` is removed, so it carries no checkout fingerprint. |
| `<persona data>/persona` | `/root/.hermes` | read-write | The persona's memory, SQLite state, profiles and acquired skills. The image's own `/root/.hermes` is empty; the code is not stored here. |
| `<persona data>/projects` | `/root/workspace` | read-write | The persona's workspace, shared with its FileBrowser app. |

The deployment directory, `.env` and the log files are never mounted into Hermes.

There is **no Docker socket** in this container. Hermes cannot start, stop, or inspect other
containers.

---

## Network, port and processes

Each persona's Hermes joins only that persona's network and publishes no host port. The WebUI
listens on `8501` behind the proxy at `https://<persona>-hermes.<TLS_DOMAIN>` after Haven
login; the gateway API port `8642` is not reachable.

The image `CMD` is the single start command: it starts the gateway in the background, pinned to
the default profile (`hermes -p default gateway run --replace`), then `exec`s the WebUI
(`bootstrap.py`) as PID 1. The pin matters: a sticky named profile in
`/root/.hermes/active_profile` would otherwise capture a bare `hermes gateway run` and be
refused. A gateway that exits stays down until the container is recreated. `./doctor.sh` checks
each persona's gateway, guards and code paths.

---

## Agent hooks: the `pre_tool_call` secret guard

`hermes/agent-hooks/secret-guard.py` is tracked source. It is a `pre_tool_call` hook that inspects
every tool call before the runtime runs it: it blocks calls that name secret material, that dump the
process environment, or that harvest secrets through a shell reader, and it escalates
persistence/control-plane changes to a human. It fails closed — an unrecognised payload is a block
(exit 2), never an allow. See [`../SECURITY.md`](../SECURITY.md) for the rule list.

The image installs the guard root-owned and declares it for every profile, fail-closed, in the
root-owned managed layer `/etc/hermes/config.yaml`
([ADR-0010](../docs/haven/adr/0010-secret-guard-integrity.md), option B). No profile can remove
or replace it, and nothing is installed or declared at deploy time. `./doctor.sh` verifies this
in each running persona Hermes.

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
   TTY prompt (for example `docker exec -it <container> <cli> -p <profile> ...`). A one-run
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

As part of that operator verification, confirm agent workspace maintenance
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
| `HERMES_COMMIT` | `hermes/Dockerfile` (build arg) | The pinned Hermes Agent commit the image installs from. Bump only with a re-checked patch and a new installer sha256. |
| `HERMES_INSTALL_SHA256` | `hermes/Dockerfile` (build arg) | sha256 of the pinned installer script. The build fails on mismatch. |
| `HERMES_INSTALL_DIR` | `hermes/Dockerfile` (build arg) | Where the pinned code installs. Default `/opt/hermes-agent`, outside every mount. |
| `HERMES_WEBUI_COMMIT` | `hermes/Dockerfile` (build arg) | The pinned Hermes WebUI commit the image clones into `/app`. The build asserts `git rev-parse`. |
| `HERMES_WEBUI_AGENT_DIR` | image `ENV` | Forces the WebUI agent dir to `/opt/hermes-agent`, ahead of the data-volume copy. |
| `HERMES_WEBUI_PYTHON` | image `ENV` | Forces the WebUI interpreter to the stable root-owned `/opt/hermes-agent/.hermes/venv/bin/python`. |
| `HERMES_WEBUI_SERVER_CWD` | image `ENV` | The server's working directory; a runtime-writable path (`/root/.hermes/webui`) in the data volume, since the agent dir is read-only to the runtime uid. |
| `HERMES_WEBUI_DISABLE_LOCAL_VENV` | image `ENV` | `1` makes bootstrap fail closed instead of creating `/app/.venv` at runtime (a write into the read-only WebUI tree) when the pinned interpreter cannot import both the WebUI deps and the Agent. |
| `HERMES_DISABLE_LAZY_INSTALLS` | image `ENV` | `1` stops Hermes' PM from installing optional extras at runtime into a dependency generation on the data volume, which boot would then load as code (#331). |
| `HAVEN_HERMES_DEPENDENCY_GUARD` | `hermes/dependency-guard.py` (image `CMD`) | Default `enforce`: Hermes refuses to start when the committed dependency selection is outside `/opt/hermes-agent`. `warn` is a rollback-only override that logs and starts. Any other value enforces. |
| `HERMES_HOME` | image `ENV` | Pins runtime dependency state (incl. the venv generation `.leases`) to the data volume `/root/.hermes`. Must never be `/opt/hermes-agent`, which is read-only to the runtime uid. |
| `HAVEN_UID`, `HAVEN_GID` | `hermes/Dockerfile` (build args) | The non-root ids the image runs as. A persona build passes the persona's mapped ids. |
| `OPENROUTER_API_KEY` | each persona profile's own `.env` | Model provider for that persona's agent work. |

---

## Credentials: `BUILDER_GITHUB_TOKEN`

`BUILDER_GITHUB_TOKEN` is the GitHub credential the builder uses to push `ai/*` branches and
open pull requests. It is supplied to the builder agent by name through the builder
agent environment only. It is not read from the deployment `.env`. Its value is never placed in
the deployment `.env`, in `.env.example`, in an Agent Canvas workspace, on the command line
(argv), in a URL, in a commit, or in any tracked file. It is separate from the read-only agent
token (see [`../SECURITY.md`](../SECURITY.md#github-credential-separation)).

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

## Related documentation

- [`../docs/haven/adr/0012-retire-legacy-openhands.md`](../docs/haven/adr/0012-retire-legacy-openhands.md)
  — the retirement of the legacy OpenHands runtime.
- [`../SECURITY.md`](../SECURITY.md) — container isolation.
- [`../README.md`](../README.md) — architecture, networks and ports.
