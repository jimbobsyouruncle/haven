# `backup/` — Encrypted Offsite Backups

| File | Purpose |
|---|---|
| `backup.sh` | Snapshots your data consistently and uploads it, encrypted, to Cloudflare R2 |
| `restore.sh` | Brings it all back — including a rehearsal mode that touches nothing live |
| `haven-backup.{service,timer}` | Nightly schedule at 03:15 (**user mode**, the default) |
| `haven-check.{service,timer}` | Monthly integrity verification (**user mode**) |
| `system/` | The **system mode** units: a two-unit nightly privilege split (capture and upload), plus the monthly integrity-check unit (see below) |
| `backup-containers.sh` | Root-only helper the system-mode capture unit calls; the only part of a system-mode backup that touches Docker |

There are two ways to run the nightly backup, chosen by the
`HAVEN_BACKUP_MODE` setting:

- **user** (the default) — today's per-user units, unchanged.
- **system** — two system units under a dedicated unprivileged account that
  together can capture all durable state without root and without any account in
  the `docker` group. See [System mode](#system-mode-fresh-install-and-migration).

---

## What is protected, and what is not

**The short version:** everything you configured through the Open WebUI interface is in the databases, and the databases are backed up. A rebuilt Pi comes back with your connections, pipes, valve settings, knowledge bases, users and groups exactly as they were.

### Inside the databases (fully covered)

Open WebUI stores essentially all of its state in SQLite, not in config files. That means these are all captured:

| What | Where it lives | Notes |
|---|---|---|
| Chat history and folders | `webui.db` → `chat`, `folder` | |
| **Model connections** | `webui.db` → `config` | Ollama and any OpenAI-compatible endpoints, including their API keys |
| **Functions / pipes** | `webui.db` → `function` | The Python **source** *and* the **valve values** you set — your RunPod pipe comes back configured, not just installed |
| **Tools** | `webui.db` → `tool` | Source and settings |
| Custom models / presets | `webui.db` → `model` | System prompts, parameters, per-model access control |
| Knowledge bases | `webui.db` → `knowledge`, `knowledge_file` | Definitions and file links |
| Users, groups, permissions | `webui.db` → `user`, `auth`, `group`, `group_member` | |
| API keys, prompts, memories | `webui.db` | |
| Admin panel settings | `webui.db` → `config` | Open WebUI persists runtime config to the database, where it takes precedence over environment variables |
| Vector store metadata | `vector_db/chroma.sqlite3` | |

### Outside the databases (also covered)

| What | Where |
|---|---|
| Uploaded documents | `webui_data/uploads/` |
| **ChromaDB binary vector index** | `webui_data/vector_db/<uuid>/*.bin` |
| `.env` configuration | Repo root — encrypted in the backup. On a bootstrapped host this is the paths-only `/etc/haven/haven.env` |
| **`stack.env`** (API keys and sign-in settings) | `/etc/haven/stack.env`, staged as `env/stack.env` (0600, regular file, never a symlink) when it is a different file from the layout file. If it cannot be copied the run is **incomplete** (`stack_env_incomplete`). The file holds credentials: it is inside the encrypted snapshot, so protect the repository password accordingly |
| Persona declarations | `/etc/haven/personas/*.env`, staged as `env/personas/<name>.env`. Only that directory is read |
| Persona owner record | `/etc/haven/owners/state.json` (the owner of Haven and other people's Matrix accounts), staged as `env/persona-owners.json`. A run that cannot copy it is **incomplete** (`persona_owners_incomplete`). To put it back: `sudo install -D -m 0600 env/persona-owners.json /etc/haven/owners/state.json` |
| Persona limits and records about people | `/etc/haven/owners/limits.json` (how many personas a standard user may have), `resets.json` (whose sign-in an admin reset), `ended.json` (when sessions were last ended) `relinks.json` (a changed Matrix link not yet accepted) and `locks.json` (Matrix accounts Haven locked), staged as `env/persona-<name>.json`. Incomplete as above. To put one back: `sudo install -D -m 0600 env/persona-limits.json /etc/haven/owners/limits.json`, and the same for the others. Then run a deploy, which publishes them to the sign-in service |
| The rest of `webui_data` | Everything except `uploads/` (copied on its own), model caches (`cache/`, `models/`), the legacy `caddy/` tree and the SQLite files the database step snapshots |
| Retired shared Hermes projects (while `hermes_data` exists) | `hermes_data/workspace` and `hermes_data/profiles/<p>/workspace` in full. Inside a workspace only `node_modules`, `venv`, `.venv`, `__pycache__`, `.cache`, `*.pyc`, sockets and live SQLite files (with their sidecars) are left out, so a project's own `tools/`, `logs/`, `backups/`, `.git/`, `Cargo.lock` or `*.log` are kept. Outside the workspaces the volatile-state list still applies |
| Files named `*.db` that are not SQLite | Copied as plain files (they used to be dropped) |
| Ollama **model list** and custom Modelfiles | `host/` — used by `restore.sh` to re-pull automatically |
| Container image versions in use | `host/container-images.txt` |
| Local edits to compose files and the pipe | `host/` |
| Git commit and any uncommitted changes | `host/git-state.txt`, `host/uncommitted.patch` |
| Retired standalone Canvas data, while `canvas_data` exists | `files/canvas_data/{persona,projects}` and `env/canvas-state-key` in the encrypted system-mode snapshot |
| Declared persona app data | `files/personas/<persona>/<dir>` in the encrypted system-mode snapshot; see [declared persona app data](#declared-persona-app-data) |

### Deliberately not covered

| What | Why | What you do instead |
|---|---|---|
| Ollama model **weights** | Tens of GB, freely re-downloadable. Backing them up would dominate the cost for zero benefit | `restore.sh` re-pulls them from the captured list, automatically |
| Tailscale machine identity | Not transferable by design — that is what makes the network trustworthy | `sudo tailscale up` on the new Pi |
| Docker images | Pinned by version in `docker-compose.yml` | `install.sh` pulls them |
| systemd units, linger | Generated deterministically | `install.sh` reinstalls them |
| Cached embeddings model | Re-downloaded on first use | Nothing |
| The ACME DNS token (`/etc/haven/acme/…`) | A credential used only by the certificate renewer; never staged | Recreate it from the Cloudflare dashboard (see [TLS](../docs/tls-acme-design.md)) |
| Persona **archives** and archived personas | Archived personas stay out of new backups ([persona guide](../persona-apps/GUIDE.md)); an archive is a separate owner-held copy | Keep the archive; restore it with `scripts/persona-restore.sh` |
| **Persona Matrix keys** (`persona/platforms/matrix/store/` and the other key store paths [below](#persona-matrix-keys)) | A deleted persona's keys must not survive in old backups ([ADR-0015](../docs/haven/adr/0015-matrix-chat.md#backups)) | After a restore, connect the persona to Matrix again |
| **Persona encryption keys** (`/etc/haven/persona-keys/`) | They are wrapped by the Pi's one-time-programmable device key and never leave the host ([ADR-0011](../docs/haven/adr/0011-persona-encryption-at-rest.md)). `backup.sh` reads nothing under `/etc/haven` except `personas/*.env`, the stack file and the persona owner record; the key store is never read, listed or staged | Provision the persona again on the new Pi; it gets a new key |
| Legacy OpenHands state (`OPENHANDS_STATE_DIR`) and conversations | The legacy OpenHands runtime is retired ([ADR-0012](../docs/haven/adr/0012-retire-legacy-openhands.md), PR #434, 2026-12-19), so new snapshots **no longer capture** its state, `.keys/`, `openhands.db` or `settings.json`. They stay in place on the host until you delete the state directory, as `doctor.sh` asks ([ADR-0014](../docs/haven/adr/0014-secret-manager.md#key-list-and-daily-health-checks-650)); the conversations under `${OPENHANDS_WORKSPACE}/conversations/` are retained data. Snapshots taken before that date still hold an `openhands/` copy until they age out, and `restore.sh` still restores it from one. The orphaned `v1_conversations/` tree inside the state directory (about 6.2 GiB) was never captured, so deleting the directory deletes it for good | Nothing for new snapshots. Keep your own copy if you want the retained data off the host |

**Net effect:** a bare new Pi needs the prerequisites installed, the repo cloned, your backup credentials recreated, and one `restore.sh` run. Then `sudo tailscale up` and `./install.sh`. Everything else returns on its own.

### The login database

While [Kanidm](../docs/haven/kanidm-login.md#backups) has been turned on, its own newest scheduled and pre-upgrade
backups are captured as `files/kanidm/`, never its live files. They hold password hashes and passkeys. A full
`restore.sh` does not download them: use [the restore command](../docs/haven/kanidm-login.md#restore). A run that
finds none while Kanidm is on is incomplete (`login_backup_missing`).

### Persona Matrix keys

The capture leaves these directories out of `<persona>_data/persona` (the Hermes
home): `platforms/matrix/store/`, the older `matrix/store/`, and both under each
`profiles/<name>/`. A run without them is complete. Connecting a persona (#631,
not built yet) must keep its keys at these fixed paths:

| Key | File in `persona/platforms/matrix/store/` | In the container |
|---|---|---|
| Key store | `crypto.db` and its companions | where the adapter puts it |
| Access token | `access-token` | under `/root/.hermes/platforms/matrix/store/` |
| Recovery key | `recovery-key` | same; `MATRIX_RECOVERY_KEY_OUTPUT_FILE` can write it there |

The pinned Hermes reads the token and recovery key only from environment
variables or `.env`, never from these files. Haven's guard has to read them
before any persona is connected. Never put either value in `.env` or
`config.yaml`: those are backed up.

A symlink on a key store path, or directly inside a key store, could carry keys
past the exclusion. The capture then leaves out that persona's whole Hermes home,
logs `persona_matrix_keys status=linked` and marks the run incomplete.

The exclusion is by path. A copy the persona or its owner makes elsewhere, such
as a `hermes backup` archive, is backed up like any other file.

### The quarantine is deliberately outside every captured tree

*History: `haven-prune.timer` and the conversation sweep are retired (ADR-0012); `install.sh` stops and disables an installed timer. Nothing schedules the script now, and data already in a quarantine root is left as it is. The rule below still holds if someone runs it by hand.*

`scripts/prune-conversations.sh` moves stale OpenHands conversation directories
into a quarantine root that is deliberately outside every tree this backup
captures, because a quarantine inside a captured tree would be swept into the next
snapshot and the later upload — growing the backup by the very data the sweep was
meant to take off the disk. The script asserts this and refuses to move anything
if the quarantine root is inside `HAVEN_DATA_DIR`, `HAVEN_APP_DIR`,
`HAVEN_WORK_DIR`, `HAVEN_HERMES_DATA_DIR`, `HAVEN_WEBUI_DATA_DIR` or
`OPENHANDS_WORKSPACE`. Quarantined conversations are therefore **not** in a backup
and are kept by hand. The sweep itself never deletes a conversation directory; its
one deletion is confined to quarantine run directories past
`HAVEN_PRUNE_QUARANTINE_RETENTION_DAYS` (default `90`, empty or `0` opts out).

## The thing that makes this actually work

Open WebUI stores everything in SQLite. ChromaDB stores vectors in SQLite too.

**Copying a SQLite file while the application is writing to it produces a corrupt copy.** It will look fine. It will upload without error. It will fail to open on the day you actually need it — which is the worst possible moment to discover the problem. This is the single most common way self-hosted backup setups turn out to be worthless.

So `backup.sh` never copies the live database files. When the stack can be paused, it copies each database **with its `-wal`, `-shm` and `-journal` sidecars** into staging without opening the live files, then checkpoints the **staged** copy and requires `PRAGMA quick_check` to pass. When pausing is not possible (or `BACKUP_NO_PAUSE=1`), it uses SQLite's online backup (`.backup`) instead. Either way the live files and their sidecars are excluded from the upload.

`VACUUM INTO` is **never** used. Its only way to name the output is to splice that name into SQL text, and the names come from container-written data. A discovered name is treated as hostile: it must pass an allow-list (every path component matches `[A-Za-z0-9._@+-]+`, is not `.` or `..`, and does not start with `-`) before it reaches any copy or `sqlite3` call. A name that fails is never touched; it is counted (`db_path_rejected`) and the run is marked **incomplete**.

### The second consistency problem: ChromaDB is split in two

Chroma keeps document metadata in `chroma.sqlite3` but keeps the actual vector index in separate binary files — `data_level0.bin`, `header.bin`, `length.bin`, `link_lists.bin` — inside UUID-named directories.

Snapshotting the SQLite half at 03:15:00 and copying the binary half at 03:15:04 means that if a document was embedded in between, **the two halves disagree**. You would restore a knowledge base whose metadata references vectors that are not in the index.

For a manual backup, point-in-time capture requires `open-webui` to be running and successfully paused. The script resumes it before upload or before switching to online capture after a partial pause. Its exit handler also attempts to resume them on capture errors and on HUP, INT, or TERM. If Docker cannot confirm that a container resumed, follow the `docker unpause` command in the warning.

A `--dry-run` never pauses: it measures the capture and reports, and pauses nothing.

Set `BACKUP_NO_PAUSE=1` to skip this. Zero downtime, but only safe if you are certain nothing is being embedded during the backup window.

The manual backup output distinguishes this opt-out, an unavailable writer, and a failed Docker pause. No migration or configuration change is required for the SQLite header and manual capture fixes. After installing the fix through the normal deployment process, the owner can run the usual backup and repository check separately and confirm the capture mode, absence of SQLite NUL warnings, and check result.

If a consistent online snapshot cannot be taken at all, the script **stops Open WebUI, copies cold, and restarts it**. A brief outage is strictly better than a backup you cannot restore. It never silently falls back to a hot copy.

### Incomplete runs are reported honestly

Some runs cannot capture everything. A discovered path fails the allow-list, an entry under `hermes_data` cannot be read, an `rsync` finishes partial (exit 23 or 24), a database cannot be captured and still fails `quick_check` after the cold copy. In every case the script does **not** pretend the snapshot is whole:

- it still uploads what it has, tagged `complete:false`;
- it logs `backup_incomplete` (never `backup_success`);
- it exits with code **3**. No unit retries it: every unit except the capture unit lists 3 in `RestartPreventExitStatus=`, and the capture unit has no `Restart=` policy at all. The system-mode units also list 3 in `SuccessExitStatus=` (so systemd does not report a successful-but-INCOMPLETE run as a failed unit); the upload and check units gained that line so an INCOMPLETE upload or check is no longer shown as a failure. It is the user-mode units that carry `RestartPreventExitStatus=` alone, with no `SuccessExitStatus=`.

Further cases are incomplete too, each with a **fixed reason code and no discovered name** in the event, `STATUS` and manifest:

| Reason | Meaning |
|---|---|
| `webui_db_missing` | `webui.db` is not in the snapshot |
| `stack_env_incomplete` | the separate stack file could not be staged as a regular file |
| `persona_declarations_incomplete` | a declaration is unreadable, a link, or has an invalid name |
| `persona_identities_missing` | `.persona-identities` is absent while a persona is declared or persona storage exists |
| `persona_declared_no_data` / `persona_declared_no_reservation` | a declared persona has no data directory, or no reservation (a retired reservation with no declaration stays fine) |
| `db_quick_check_failed` | a persona or Canvas SQLite database fails `quick_check` in staging (a database under a `projects/` tree is only logged as an event, `scope=projects`) |
| `plain_db_copy_failed` | a non-SQLite `*.db` file could not be copied as a plain file |
| `webui_data_unreadable` | part of `webui_data` could not be read |

If the helper that pauses persona containers fails to pause one, or cannot list them, the persona capture is recorded as `consistency=online`, never `paused`.

`backup_failed` (exit 1) stays reserved for a run that aborted. An incomplete run is a distinct, non-retryable outcome. `doctor.sh` counts both `backup_failed` and `backup_incomplete` **since the last `backup_success`**, so a clean run resets the counters, and it counts **distinct runs** (distinct `ts=` values), not lines: a failed run writes two `backup_failed` lines, so the count is per run.

The backup unit also **bounds its own retries**. `haven-backup.service` sets `StartLimitIntervalSec=1h` and `StartLimitBurst=2`, so even a hard failure (exit 1) can be retried at most twice in an hour before systemd gives up. This is what stops a run that fails the same way every time from trying again every 15 minutes.

### When the backup cannot read the data

With `HAVEN_UID` set, a retained `hermes_data` is owned by that uid, not by you. The nightly backup runs as *you*, from a systemd **user** unit. If your account cannot read that tree, nothing under it can be captured, and no retry will ever change that.

Before it touches a single container, `backup.sh` checks whether it can read `hermes_data` and `webui_data`. If it cannot, it:

- logs `backup_data_unreadable` with the tree name and **both** uids (the owner, and the uid the backup runs as) — and prints the same pair in plain English, with the fix;
- marks the run **INCOMPLETE** and exits **3**, so systemd never retries it;
- **stops no container**. There is nothing to gain from an outage here, so there is no cold copy.

The fix is to run the backup as the account that owns the data, or to grant this account read access to the tree.

## Why restic and R2

**restic** encrypts on the Pi before anything is transmitted, so Cloudflare holds ciphertext it cannot read. It deduplicates at block level, so the second backup of a 2 GB database uploads only the few megabytes that changed. And it keeps snapshots, so you can recover "last Tuesday", not merely "latest" — which is what saves you when corruption went unnoticed for a week.

**Cloudflare R2** charges roughly \$0.015/GB/month and **nothing for egress**. That second point matters more than it looks: with most providers, the day you restore 50 GB is the day you get an unexpected bill. Restoring from R2 costs nothing in bandwidth.

A typical setup — a few thousand chats, a few hundred documents — lands well under a dollar a month.

---

## Setup

`./install.sh` walks you through this interactively. What it needs first:

### 1. Create an R2 bucket

Cloudflare dashboard → **R2 object storage** → **Create bucket**. Name it `haven-backup`. Any location works; pick one near you.

### 2. Create a scoped API token

**R2** → **Overview** → **Manage** next to **API Tokens** → **Create Account API token**:

| Setting | Value | Why |
|---|---|---|
| Permission | **Object Read & Write** | Not *Admin*. This token cannot create or delete buckets, only work with objects |
| Buckets | **Apply to specific buckets only** → your bucket | Least privilege. A leaked token reaches one bucket, nothing else |

Copy the **Access Key ID** and **Secret Access Key** now — the secret is shown once.

You also need your **account ID**, visible on the R2 Overview page. The endpoint is derived from it: `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`.

Haven can later replace this token by itself every 90 days (system mode): see [ADR-0014](../docs/haven/adr/0014-secret-manager.md#r2-backup-token).

### 3. Run the installer

```bash
./install.sh
```

It prompts for those four values, generates a strong repository password, writes everything to `~/.config/haven-backup/` with mode 0600, initialises the encrypted repository, installs the systemd timers, and offers to run the first backup.

### 4. Store the repository password off the Pi

```bash
cat ~/.config/haven-backup/repo-password
```

Put it in a password manager. **Now, not later.**

restic has no recovery mechanism. If the drive dies and the password dies with it, your backups are permanently unreadable — by design. That property is exactly what makes the encryption trustworthy, and exactly what makes this step non-optional.

---

## Where credentials live

```
~/.config/haven-backup/          (0700)
├── r2.env           (0600)  R2 keys + repository URL
└── repo-password    (0600)  the encryption key
```

**Deliberately outside the git repository.** No `git add`, no stray `tar czf` of the project folder, and no CI checkout can sweep them up. They are also kept separate from `.env`, so a compromise of the application stack does not automatically hand over the ability to destroy your backup history.

Both scripts **refuse to run** if either file is not mode 0600 — with one
exception for systemd: a file resolved under `$CREDENTIALS_DIRECTORY` (the
`LoadCredential=` tmpfs copy, materialised 0400/0440 root-owned and recreated on
every start) is accepted at mode 0400 or 0440, because it can never be
`chmod 600`. A file read from `HAVEN_BACKUP_CRED_DIR` — the user-mode path —
still has to be exactly 0600, and the failure message keeps the `chmod 600`
advice. On the systemd path the message names the real rule instead (no
impossible `chmod` advice). They also
**refuse to run** when `HAVEN_BACKUP_CRED_DIR` is, or is inside,
`HAVEN_APP_DIR`, `HAVEN_DATA_DIR` or `HAVEN_WORK_DIR`: a credential
directory inside one of those trees would be swept up by a git operation or by
the very data a restore writes. In user mode `HAVEN_BACKUP_CRED_DIR` is
`BACKUP_CONF_DIR`, so the boundary is the same one as before.

`backup.sh` runs that check only on the phases that actually read a credential
file. A `--stage-only` capture (the system-mode capture unit) loads no
credential and uses no network, so it is exempt; every other phase, including
`--dry-run`, still refuses a misplaced credential directory. `restore.sh` always
reads a credential file, so its check always applies.

In system mode the units read the credentials from the root-owned credstore
`/etc/credstore/haven-backup/` via `LoadCredential=`; when that is set, the
systemd-provided `$CREDENTIALS_DIRECTORY` takes precedence and the location
check does not apply (systemd chose a private tmpfs it owns). A manual
system-mode `backup.sh` or `restore.sh` run reads them from
`HAVEN_BACKUP_CRED_DIR`, which resolves to that same credstore.

---

## Where the data lives

Both scripts take every host path from the shared helper
`scripts/lib/haven-env.sh`. With no settings the layout is exactly the
default. When `HAVEN_DATA_DIR` and `HAVEN_WORK_DIR` move, the snapshot
layout does **not** change: the manifest is still "layout v2", with paths
relative to `HAVEN_DATA_DIR` and the same names. A snapshot taken before a
relocation restores into the split layout.

| Setting | Used for | Default |
|---|---|---|
| `HAVEN_DATA_DIR` | the data being backed up (`webui_data/`, `hermes_data/`, `ollama_data/`) | the repo directory |
| `HAVEN_LOG_DIR` | the default location of `backup.log` in user mode | the repo directory |
| `BACKUP_LOG` | the backup log file; in system mode it defaults to the units' `LogsDirectory=` (`/var/log/haven-backup/backup.log`), in user mode to `$HAVEN_LOG_DIR/backup.log` | mode-dependent |
| `HAVEN_WORK_DIR` | `.backup-staging`, `.restore-work`, the restore-test result and lock | the repo directory |
| `HAVEN_ENV_FILE` | the env file, staged as `env/.env` | `$HAVEN_APP_DIR/.env`; if absent, `HAVEN_ENV_FILE_FALLBACK` (default `/etc/haven/haven.env`) when it exists |
| `BACKUP_GROUP_GID` | the ONE supplementary group the status container is given so it can read `BACKUP_LOG`; `install.sh` resolves the `haven-backup` group's gid by name in system mode, and uses the container's own primary gid in user mode | mode-dependent |
| `BACKUP_CONF_DIR` | the user-mode credential directory | `~/.config/haven-backup` |
| `HAVEN_BACKUP_CRED_DIR` | the directory the scripts read credentials from (default follows the mode: `BACKUP_CONF_DIR` in user mode, `/etc/credstore/haven-backup` in system mode) | mode-dependent |
| `RESTIC_CACHE_DIR` | the restic cache (`<repo>/snapshots/<prefix>/` and `<repo>/index/` live under it) | `~/.cache/restic`; `/var/cache/haven-backup` in system mode |

Pre-restore safety copies (`webui_data.pre-restore-*`,
`hermes_data.pre-restore-*`) still stay beside the data, on the same filesystem.

### The backup log's mode and group contract

`backup.log` is written by this directory's scripts and read by the status
container, which is a DIFFERENT identity. Its mode therefore follows the mode:

| Backup mode | Log mode | Owner | Who can read it |
|---|---|---|---|
| `user` (default) | `0600` | the invoking account | that account only — unchanged |
| `system` | `0640` | `haven-backup:haven-backup` | the backup account and its group |

The log is **never** mode `0644`. In system mode the status container reads it
with exactly one supplementary group, the `haven-backup` gid
(`BACKUP_GROUP_GID` in `docker-compose.yml`); it keeps uid 1000 and its primary
gid for the Docker socket, and stays read-only with every capability dropped.

`install.sh` STEP 7 repairs an EXISTING log as root: `chown
haven-backup:haven-backup` and `chmod 640`, so a host deployed before
this contract converges on the next deploy with no by-hand step. STEP 8 writes
`BACKUP_GROUP_GID` as `${BACKUP_GROUP_GID:-<resolved>}`, so an owner override
survives reinstalls, and it fails closed when the `haven-backup` group
cannot be resolved by name.

Why this exists: with mode 0600 the status container could not open the file, so
the Backups tile reported a quiet "no log" while the writer's log held a
success. The reader was blind, not the backup.

---

## Daily use

```bash
./backup/backup.sh                    # run a backup now
./backup/backup.sh --dry-run          # stage, report, upload nothing, pause nothing
sudo ./backup/backup.sh --check       # verify integrity (slow, reads data)
./backup/restore.sh --list            # list snapshots
sudo ./backup/restore.sh --test       # rehearse a restore (runs weekly by itself in system mode)
./backup/restore.sh                   # real restore, interactive
```

Schedule status:

```bash
systemctl --user list-timers 'haven-*'
journalctl --user -u haven-backup.service -n 50
grep '^EVENT' backup.log | tail -20
```

### Manual runs on a system-mode host

The commands above assume **user mode** (the default): they run as your login
account and resolve the user-mode paths. On a host migrated to system mode
(`HAVEN_BACKUP_MODE=system`, layout at `/etc/haven/haven.env`), a
bare `sudo ./backup/backup.sh` (or `restore.sh`) runs as root and resolves
**user-mode** paths, so it looks for credentials in `/root/.config/haven-backup`
and dies with `No credentials at /root/.config/haven-backup/r2.env`.

Run the script with the layout file named explicitly instead. That is what the
units do, and it resolves the system-mode credential directory and log path:

```bash
sudo env HAVEN_ENV_FILE=/etc/haven/haven.env ./backup/backup.sh --check
sudo env HAVEN_ENV_FILE=/etc/haven/haven.env ./backup/restore.sh --test
```

Prefer the units for a normal run — they carry the sandbox and the credentials
themselves:

```bash
sudo systemctl start haven-backup-capture.service    # capture, then upload
sudo systemctl start haven-backup-check.service      # monthly integrity check
```

In system mode the log is `/var/log/haven-backup/backup.log` (the same file
`doctor.sh` reads), so watch it with `sudo grep '^EVENT' /var/log/haven-backup/backup.log`.

The status page reads that same file. `scripts/lib/haven-env.sh` resolves
`BACKUP_LOG` once from the mode, `install.sh` writes the resolved value into the
stack env file, and `docker-compose.yml` mounts exactly that path read-only into
the status container. There is one resolved path, not two: the reader cannot
drift from the writer, so a real success shows as `Backup: ok`.

### Retention

Seven daily, four weekly, six monthly snapshots — about 17 restore points covering six months, with deduplication meaning they cost far less than 17× a single backup. Override with `KEEP_DAILY`, `KEEP_WEEKLY`, `KEEP_MONTHLY`.

---

## Restoring

### Onto the same Pi

```bash
./backup/restore.sh
```

Pick a snapshot. The script verifies the recovered databases **before** touching anything live, moves your current `webui_data` to a timestamped safety copy rather than deleting it, requires you to type `RESTORE`, stops the container, restores documents then databases, and clears stale WAL files.

### Onto a brand-new Pi

1. Work through **Prerequisites** in the [main README](../README.md)
2. `git clone` the repository
3. Recreate `~/.config/haven-backup/` with your R2 credentials and the password from your password manager:

   ```bash
   mkdir -p ~/.config/haven-backup && chmod 700 ~/.config/haven-backup
   cat > ~/.config/haven-backup/r2.env <<'EOF'
   RESTIC_REPOSITORY=s3:https://<ACCOUNT_ID>.r2.cloudflarestorage.com/<BUCKET>
   RESTIC_PASSWORD_FILE=/home/pi/.config/haven-backup/repo-password
   AWS_ACCESS_KEY_ID=<KEY_ID>
   AWS_SECRET_ACCESS_KEY=<SECRET>
   AWS_DEFAULT_REGION=auto
   EOF
   chmod 600 ~/.config/haven-backup/r2.env
   # then write the password into repo-password and chmod 600 it
   ```

4. **New machine only, before the restore:** `sudo bash scripts/userns-init.sh`. Haven runs Docker with `userns-remap`, and `restore.sh` gives the restored files their mapped owners only once `/etc/haven/userns-base` exists. This step creates it on a host with no Haven data and no Docker containers, images or volumes, and changes nothing otherwise. A machine restored without this step stays rootful (`./doctor.sh` warns); move it later with `sudo bash scripts/userns-cutover.sh check`.
5. `sudo env HAVEN_ENV_FILE=/etc/haven/haven.env ./backup/restore.sh --latest` (as root: a remapped host needs it) — this restores `.env` too, so your RunPod settings come back automatically
6. During the restore, answer **yes** when it offers to re-pull your Ollama models — it knows which ones you had
7. `sudo tailscale up` — machine identity is not transferable, so the new Pi must re-authenticate
8. `./install.sh`

**Using the restored `stack.env` on a new Pi.** `restore.sh` never overwrites a live file. When the snapshot holds `env/stack.env`, it saves it next to the live stack file as `stack.env.restored-<stamp>` (0600), and prints only that file's name. On a new Pi that has run `scripts/bootstrap.sh`, compare it with the generated `/etc/haven/stack.env` and copy over what you need, for example:

```bash
sudo diff <(cut -d= -f1 /etc/haven/stack.env | sort) <(cut -d= -f1 /etc/haven/stack.env.restored-<stamp> | sort)
sudo install -m 0600 -o root -g root /etc/haven/stack.env.restored-<stamp> /etc/haven/stack.env
sudo shred -u /etc/haven/stack.env.restored-<stamp>
```

Do not paste its contents anywhere. Before `./install.sh`, check that the layout paths in `/etc/haven/haven.env` still point at the new Pi's directories. If the host is not bootstrapped (the stack file is the same file as `.env`), the copy is saved as `.env.stack-restored-<stamp>`. Persona declarations are in the snapshot under `env/personas/`; restore one with `restic restore SNAPSHOT --target "$SCRATCH" --include '/**/env/personas'`, then place it in `/etc/haven/personas/` after review.

At that point the UI should show your chats, documents, knowledge bases, connections, users, and your RunPod pipe already enabled with its valve settings intact.

### Recovering a single file

```bash
set -a; source ~/.config/haven-backup/r2.env; set +a
restic restore latest --target /tmp/recover --include '*/files/docs/thatfile.pdf'
```

---

## Verified weekly

In system mode `haven-backup-restore-test.timer` runs `restore.sh --scheduled` every Saturday at 05:30. Backups stay nightly (restic is already incremental). The test:

1. Skips itself, exit 75 "busy", if the capture, upload, check or forget unit (or another restore test) is running. It leaves the previous result alone and tries again next week.
2. Refuses, with a failed result, if free space is below the snapshot size plus a margin (10%, at least 1 GiB), or if the size cannot be read.
3. Restores the newest snapshot into the encrypted scratch directory (below) and runs SQLite's integrity check on every recovered database.
4. **Never restores persona data.** `files/personas` is excluded (ADR-0011, #398). The test lists the persona paths' metadata and reads a rotating 1/20th of the repository's data (`restic check --read-data-subset=N/20`), so all stored data is read within 20 weekly runs. If a persona tree still shows up in the scratch copy, the run fails.
5. **Destroys the scratch key** after the run, whatever its result: root's `ExecStopPost=` step runs on success, failure, timeout and kill.
6. Writes `/var/lib/haven-backup/restore-test-result` (fixed words and numbers; never credentials): time, exit code, status, reason, snapshot id, databases checked and passed, persona paths listed, `scratch_removed`, `scratch_encrypted` and `scratch_erased`. `scratch_erased=yes` means the key was confirmed absent; anything else reads `no`. `doctor.sh` warns when the last test failed or is older than 8 days, and fails on a plaintext leftover, an unconfirmed erasure or a scratch key that outlives its run.

The credentials come from `LoadCredential=`, like the upload unit, and are never printed. A failed run is not retried; see `journalctl -u haven-backup-restore-test.service`.

## Encrypted validation scratch

Every backup check and test restore writes only to `/var/lib/haven-backup/.validation`: an fscrypt directory under a new random key for each run, held only in kernel memory (ADR-0011, amendment 2026-12-29). The only other writes are the result file, the lock and the log.

| Routine | What it writes, and where |
|---|---|
| Weekly restore test (`restore.sh --scheduled`) | Restored files, restic cache, temporary files: all in the scratch directory |
| `restore.sh --test [--keep]` by hand | The same. Needs root; the directory is root's alone |
| Monthly `haven-backup-check.service` and `backup.sh --check` | restic cache, check cache and temporary files in the scratch directory. By hand this needs root |
| `quick_check` of staged databases during the nightly capture | Copies and SQLite temporary files inside the encrypted `.backup-staging` |
| Snapshot probe in `doctor.sh` | Nothing (`--no-cache`) |
| `sqlite3` checks in `restore.sh --test` | SQLite temporary files in the scratch directory |

**Without encryption** (no ext4 `encrypt` on `/var/lib/haven-backup`, a user-mode account without root, or a failed setup) a restore test writes nothing and fails with `reason=scratch_not_encrypted`. The integrity check still runs, with `--no-cache`, so a damaged backup is not hidden. There is no plaintext fallback. One validation run uses the directory at a time: a second restore test reports busy (exit 75), and a second check runs without a cache.

Only backup, upload and backup-removal runs keep a persistent restic cache; `install.sh` empties `/var/cache/haven-backup-root` after its own first runs.

By hand, on a system-mode host:

```bash
sudo env HAVEN_ENV_FILE=/etc/haven/haven.env ./backup/restore.sh --test          # restore, verify, destroy the key
sudo env HAVEN_ENV_FILE=/etc/haven/haven.env ./backup/restore.sh --test --keep   # keep the encrypted copy
sudo env HAVEN_ENV_FILE=/etc/haven/haven.env ./backup/restore.sh --clean-scratch # destroy it, and remove old leftovers
```

A kept copy lasts until `--clean-scratch`, the next validation run or a reboot; each ends its key. `--clean-scratch` also removes plaintext `.restore-test-*` copies left by earlier versions and `restic-check-cache-*` folders. It refuses while a backup unit is active, and never follows a symlink or crosses a mount. Plaintext from earlier test restores may still survive in flash.

A real recovery (`restore.sh` without `--test`) is not a validation run: it needs no encryption, so it works on a new Pi.

An untested backup is a hypothesis. The monthly `--check` timer verifies the *repository*; the weekly restore test proves the *data* comes back usable.

---

## Hardening further

### Ransomware resistance

The default setup has one real weakness: the credentials on your Pi can both write *and* delete. An attacker with access to the Pi could run `restic forget --prune` and destroy your history before encrypting your live data. That is the standard second stage of a targeted ransomware run.

restic's `backup` operation is inherently additive — it never modifies or removes existing objects — so it works cleanly with immutable storage. The only complication is that restic writes lock objects it later deletes, so exclude the `/locks` path from any retention lock.

To harden: enable **R2 Object Lock** on the bucket, and issue the Pi a token that cannot delete. Retention then has to move off the Pi, because a client that can prune is a client that can destroy history. Run `restic forget --prune` manually from a trusted machine instead, and drop the `--prune` step from the nightly run.

Worth doing if this data matters to you. Not necessary on day one.

### Removing a persona from backups

The admin console (and `scripts/persona-delete.sh` callers) can ask for a deleted or archived persona to be removed from the backups too ([ADR-0009](../docs/haven/adr/0009-web-admin-console.md#removing-a-persona-from-backups)). The agent never holds the restic password or R2 keys. It writes the persona names to a root-owned request file, `/var/lib/haven-backup/forget-request` (one name per line, 1 to 20 names), and starts `haven-backup-forget.service`. That unit loads the credentials itself (`LoadCredential=`, as the upload unit does) and runs `backup.sh --forget-personas`, which calls `backup/backup-forget-persona.sh`:

1. It validates every name (the persona rule; `canvas` and reserved names refused), reads and deletes the request file, and refuses a persona whose `<persona>_data` directory still exists.
2. It refuses to run while the capture, upload or check unit is active, and while another removal runs. restic's own exclusive repository lock is the second guard. Either way the result is `busy`, nothing changes and the request can be sent again.
3. `restic rewrite --forget --host <this host> --tag haven --tag hybrid-ai --exclude '/**/files/personas/<persona>'` for each persona, then `restic prune`. Snapshots hold no archive directory, so no archive path is excluded.

It writes `/var/lib/haven-backup/forget-result` (no credential, URL, path or restic output): one `persona=<name> status=<removed|blocked_object_lock|busy|failed> reason=<code>` line per persona. `doctor.sh` shows the last result. Exit codes: `0` removed, `1` failed, `2` request refused, `4` blocked by Object Lock or a token that cannot delete, `75` busy.

**Object Lock.** With [R2 Object Lock](#ransomware-resistance), or a token that cannot delete, the rewrite or prune is denied and the result is `blocked_object_lock` (exit 4). The data stays in R2 until its lock expires, so run the persona guide's steps ("Remove an archived persona from backups") from the trusted retention machine. The delete on the Pi is never undone by a failed removal. A denied rewrite can leave an extra rewritten snapshot beside the original; nightly retention clears it.

Snapshots keep the persona's name and UID/GID in `env/persona-identities`, which holds no data.

### Second copy

R2 is one provider. For genuinely important data, run a second repository to a local USB disk:

```bash
RESTIC_REPOSITORY=/mnt/usb-backup RESTIC_PASSWORD_FILE=~/.config/haven-backup/repo-password ./backup/backup.sh
```

Two providers, two failure modes, one password to remember.

---

## System mode (fresh install and migration)

System mode runs the backup as two system units under a dedicated, unprivileged
account. It exists so the nightly backup can read ALL durable state — including
the container-owned data trees — without running as root and without putting any
account in the `docker` group. The two units split the job:

| Unit | Reads durable state | Docker | Network | Credentials |
|---|---|---|---|---|
| `haven-backup-capture.service` | yes, with `CAP_DAC_READ_SEARCH` | no | no (`PrivateNetwork=yes`) | no |
| `haven-backup-upload.service` | no | no | yes | yes (`LoadCredential=`) |

The capture writes a consistent copy to its `StateDirectory`; the upload sends
that copy to R2 and holds the only copy of the credentials. Neither unit can do
the other's job, so a compromise of either half is contained. A single fixed,
root-owned helper (`backup-containers.sh`) pauses the legacy writers and the
persona containers, and attests that no container of the retired standalone
Canvas is running.

### Retired standalone Canvas data

The standalone Canvas is retired (#566), but its data is not deleted. While
`${HAVEN_DATA_DIR}/canvas_data` exists, system-mode capture cold-copies its
`persona` and `projects` trees and the settings key, as
`files/canvas_data/{persona,projects}` and `env/canvas-state-key`. A missing or
unreadable tree, a missing key or id, or a partial copy makes the run incomplete.
Deleting `canvas_data` ends the capture; older snapshots keep their copy.

Restore of a snapshot with a complete Canvas copy needs root. It puts the files
back with the stack's `CANVAS_UID`/`CANVAS_GID`, or else the ids the snapshot
recorded, keeps any previous tree under `canvas_data.pre-restore.*/previous`, and
writes the settings key to `canvas_data/settings-key.recovered` (root, 0600).
Nothing starts: no service uses this data. On a host whose stack environment has
no Canvas ids, add the two lines the restore prints so backups keep capturing it.

### What card F creates (one bootstrap, on the host)

Installing the account and the credentials on a host is card F's job. It is the
ONLY manual step; everything after it runs from the units. Card F must create:

1. **The account** — a no-login system account `haven-backup`
   (`User=`/`Group=` in the units). It is NOT added to the `docker` group.
2. **The service runtime directory** — systemd manages `/run/haven-backup`
   for account-owned runtime data. The root helper creates its separate
   `/run/haven-backup-control` directory with owner `root`, group
   `haven-backup`, and mode `2750`. Capture can read the non-secret records
   there. The helper clears them after capture, and reboot clears the runtime
   directory. The helper and capture script use the new path together, so
   deploy them from the same revision through the normal installer. Existing
   systemd units and credentials need no edits, and existing backups require
   no migration.
3. **The credential store** — `/etc/credstore/haven-backup/` (root, mode
   `0700`), holding:
   - `/etc/credstore/haven-backup/r2.env` (root, mode `0600`)
   - `/etc/credstore/haven-backup/repo-password` (root, mode `0600`)

   Every phase that reads a credential file looks here, because
   `HAVEN_BACKUP_CRED_DIR` resolves to this directory in system mode: the
   upload unit via `LoadCredential=` (which sets `$CREDENTIALS_DIRECTORY`), and
   any manual `backup.sh` / `restore.sh` run directly from here.
4. **The layout env file** — `/etc/haven/haven.env`, root-owned, mode
   `0644`, with these settings (names and paths only, never a secret):
   - `HAVEN_APP_DIR=/opt/haven`
   - `HAVEN_ENV_FILE=/etc/haven/haven.env`
   - `HAVEN_STACK_ENV_FILE=/etc/haven/stack.env`
   - `HAVEN_DATA_DIR=/var/lib/haven`
   - `HAVEN_WORK_DIR=/var/lib/haven/work`
   - `HAVEN_LOG_DIR=/var/log/haven`
   - `OPENHANDS_WORKSPACE` (`/var/lib/haven/agent-workspace`)
   - `AGENT_REPOS_DIR` (`/var/lib/haven/agent-repos`)
   - `OPENHANDS_STATE_DIR` (`/var/lib/haven/openhands`)
   - `RESTIC_CACHE_DIR=/var/cache/haven-backup`
   - `HAVEN_HERMES_HOME_DIR=/var/lib/haven/hermes-home`
   - `HAVEN_BACKUP_MODE=system`
   - `BACKUP_CONTAINER_CONTROL=external`
   - `HAVEN_UID` / `HAVEN_GID` (the `haven` account's ids)

   The units carry their OWN `Environment=` values
   (`HAVEN_ENV_FILE=/etc/haven/haven.env` **and**
   `HAVEN_STACK_ENV_FILE=/etc/haven/haven.env`,
   `HAVEN_BACKUP_MODE=system`, `BACKUP_CONTAINER_CONTROL=external`,
   `HAVEN_WORK_DIR=/var/lib/haven-backup`,
   `RESTIC_CACHE_DIR=/var/cache/haven-backup`). A systemd `Environment=`
   value takes precedence over the env file, so a drifted layout file cannot
   change what a unit does. Only the paths a unit does NOT pin come from
   `/etc/haven/haven.env`.

   **Cache ownership is converged by the installer, not by hand.** The units'
   `CacheDirectory=haven-backup` chowns only the top directory, so a nested
   directory left behind by an earlier root run stays root-owned and restic fails
   three levels down (`<repo>/snapshots/<prefix>/`). Two things prevent that:

   - `install.sh` runs `reconcile_backup_cache_ownership` on **every**
     installation, because it rides the scheduler-repair path. It walks the
     resolved cache with `find "$cache" ! -user haven-backup -print -quit`
     and, only when a foreign-owned entry exists, runs
     `chown -R haven-backup:haven-backup "$cache"` and logs
     `backup_cache_ownership_repaired`. A second run repairs nothing and logs no
     repair event. It only ever touches that one path: never
     `/var/lib/haven-backup` (staging, `StateDirectory=`) and never
     `/etc/credstore/haven-backup`. Symlinks inside the cache are warned
     about, never followed. A missing `haven-backup` account warns and logs
     `backup_cache_reconcile_skipped reason=no_account`; it is never fatal.
   - A root-invoked `backup.sh` (including `--init`) gets
     its **own** cache, `RESTIC_CACHE_DIR=/var/cache/haven-backup-root`,
     through the `RESTIC_CACHE_DIR` override rather than `systemd-run`. So no
     entry under `/var/cache/haven-backup` is root-owned after setup, while
     `--init` on a host with no repository yet still works.

   In system mode an unusable cache with no writable fallback is **fatal**: the
   run aborts before staging, in seconds, with `restic_cache_unusable` carrying
   the offending `path`, its `owner` (uid:gid), its `mode` and a `fix=` hint. User
   mode keeps the older behaviour: it unsets `RESTIC_CACHE_DIR` and continues.

   `BACKUP_LOG` is **not** pinned by the units. The shared helper resolves it
   from the mode: in system mode it is `/var/log/haven-backup/backup.log`,
   the units' `LogsDirectory=` (the one directory systemd grants write access to
   under `ProtectSystem=strict`); in user mode it stays
   `$HAVEN_LOG_DIR/backup.log`. `doctor.sh` and the status page read the SAME
   resolved path, so they watch the file the units actually write. The status
   service's bind source is `${BACKUP_LOG:?...}`, written into the stack env file
   by `install.sh`; an unset value refuses the compose parse. The upload and check units each
   carry `LogsDirectory=haven-backup`; the capture unit already did.

   `HAVEN_STACK_ENV_FILE` is pinned at the **0644 layout file**, not the
   0600 root-only `stack.env`, in every system-mode unit. The units run as
   `haven-backup` with no `CAP_DAC_READ_SEARCH`, and the shared env helper
   fails closed when a file it is told to read exists but cannot be read; without
   the pin the unit would exit 1 before restic ran. The layout file holds only
   names and paths, never a secret, so the backup account needs no access to
   `stack.env`. This mirrors the forced-command deploy fix.
5. **The units** — `install.sh`, run as root, installs `backup/system/*` into
   `/etc/systemd/system/`, daemon-reloads, and enables
   `haven-backup-capture.timer` and `haven-backup-check.timer`.

When `HAVEN_BACKUP_MODE` is unset (or `user`), none of this applies and the
per-user units behave exactly as before.

### Verify a run

```bash
systemctl list-timers 'haven-*'                  # see the next capture
systemctl start haven-backup-capture.service     # run one now
journalctl --system -u haven-backup-capture.service -n 50
journalctl --system -u haven-backup-upload.service  -n 50
systemctl show -p Result haven-backup-capture.service
cat /var/lib/haven-backup/.backup-staging/STATUS                 # complete | incomplete
```

A capture that finishes with `STATUS` `complete` starts the upload immediately
(`OnSuccess=`), and the uploaded snapshot is tagged `complete:true`. An
`incomplete` capture still uploads (so partial data is kept) but is tagged
`complete:false` and never retried, because the data was already missing when it
was captured.

---

## Troubleshooting

A failed upload probe aborts with backup exit 1 and records Restic’s exit status and a fixed reason. Older Restic versions may report specific errors as a generic failure. The upload never attempts repository creation.

| Symptom | Cause | Fix |
|---|---|---|
| `No credentials at ~/.config/...` | Backups never configured | Run `./install.sh` |
| `No credentials at /root/.config/haven-backup/r2.env` on a system-mode host | The run resolved USER-mode paths because the layout file was not found; the credentials live in `/etc/credstore/haven-backup` | Run it as `sudo env HAVEN_ENV_FILE=/etc/haven/haven.env ./backup/backup.sh ...`, or start the unit: `sudo systemctl start haven-backup-capture.service`. A bare `sudo ./backup/...` picks up the layout fallback (`/etc/haven/haven.env`) when `$HAVEN_APP_DIR/.env` is absent, so it resolves system-mode paths too |
| `tee: /var/log/haven-backup/backup.log: Read-only file system` | A system-mode unit writing its log outside its `LogsDirectory=` (an old unit file without `LogsDirectory=haven-backup`) | Update the units: re-run `./install.sh` as root, then `sudo systemctl daemon-reload` |
| `unable to open cache: ... permission denied` | A directory under the restic cache (`<repo>`, `<repo>/snapshots/<prefix>/`, `<repo>/index/`) is owned by another uid, usually after an earlier root run. `backup.sh` probes to that depth, so it sees this | Self-healing in both modes: `backup.sh` logs `restic_cache_unwritable` and falls back to a writable cache (`restic_cache_fallback`). In SYSTEM mode the fallback is the last resort: with no writable fallback the run aborts in seconds with `restic_cache_unusable` naming the path, owner and mode. `./install.sh` as root reconciles the ownership on its next run (`backup_cache_ownership_repaired`); by hand it is `sudo chown -R haven-backup:haven-backup /var/cache/haven-backup` |
| `has permissions 644; expected 600` | Permissions drifted on a `HAVEN_BACKUP_CRED_DIR` file | `chmod 600 ~/.config/haven-backup/*` |
| `has permissions ...; a systemd LoadCredential copy must be 0400 or 0440` | A `$CREDENTIALS_DIRECTORY` copy has an unexpected mode | None: systemd materialises that tmpfs copy (0400/0440) on every start. If it reports another mode, check the `LoadCredential=` source file's mode |
| `repository_missing` (Restic exit 10) | Restic could not find a repository at the configured location | Verify the endpoint, bucket and prefix. For an existing backup, investigate the missing repository. Use explicit `--init` only when deliberately provisioning a new repository |
| `repository_lock_failed` (Restic exit 11) | Restic could not acquire a repository lock | Check for another running Restic operation before investigating stale locks |
| `repository_password_incorrect` (Restic exit 12) | Restic rejected the repository password | Verify the repository password configured for the backup account |
| `repository_access_unknown` | Restic returned an exit status without a specific probe diagnosis | Check backend connectivity, credentials, permissions and cache access from the failing backup context |
| `restic init failed` | Wrong account ID, bucket, or token | Verify the endpoint URL and that the token has Object Read & Write on that bucket |
| `Could not capture ... via SQLite` | The database could not be captured online (e.g. `sqlite3` missing, or a WAL database in a directory the user cannot write) | `sudo apt-get install -y sqlite3`. The script falls back to a verified cold copy; if that also cannot capture it, the run is marked INCOMPLETE (exit 3), not failed |
| `backup_incomplete` in the log, exit code 3 | The run uploaded but missed durable state (a rejected path, an unreadable entry, a partial rsync, an unverifiable database) | Check the events around it (`db_path_rejected`, `hermes_data_unreadable`, `rsync_partial`, `backup_data_unreadable`, `cold_copy_failed`). This is not retried automatically, by design |
| `backup_data_unreadable` | The backup runs as an account that cannot read `hermes_data` or `webui_data` (usually because `HAVEN_UID` makes the container own the tree). The log prints both uids | Run the backup as the account that owns the data, or grant this account read access to it. Until then the run is INCOMPLETE (exit 3) and stops no container |
| `cold_copy_failed` | A database could not be captured even with its container stopped (so it failed `quick_check` cold too) | It is left out of the snapshot and the run is marked INCOMPLETE (exit 3). A retry will not fix it: investigate why that database cannot be read, then run again |
| Backup never runs overnight | Linger not enabled | `sudo loginctl enable-linger $USER` |
| `repository is already locked` | A previous run was killed | `restic unlock` after confirming nothing is running |
| `status=busy` / exit 75 in `forget-result` | A persona removal was refused because the nightly backup or check was running or held the repository | Nothing changed. Ask for the removal again after the backup finishes |
| `status=blocked_object_lock` / exit 4 in `forget-result` | The bucket's Object Lock, or a token that cannot delete, denied the rewrite or prune | Expected with Object Lock. Run the persona guide's removal steps from the trusted retention machine |
| Integrity check fails | Repository corruption | Do not prune. Try `restic repair index`, and treat existing snapshots as suspect |
| Backup is slow | First run uploads everything | Subsequent runs are incremental and typically finish in seconds |
| `wrong password or no key found` | Wrong repository password | There is no recovery. This is why it goes in a password manager |

## Backup evidence after deployment

Doctor reports backup configuration, timer and local log status during
deployment. Verify the Backups tile separately when changing its reader or
mount. Use a scratch restore to verify recoverability from a selected snapshot.

## Persona identity reservations

The host operator provisions named Haven personas with
`sudo /opt/haven/scripts/provision-persona.sh <persona>`. Use
`sudo /opt/haven/scripts/provision-persona.sh <persona> --check` to verify the
account, group, reservation and directory metadata. The command uses the
Haven layout configuration and requires an existing root-controlled data
directory. Its output contains the assigned UID/GID and the data directory.
Existing unmanaged accounts or data require operator review before adoption.

Keep `$HAVEN_DATA_DIR/.persona-identities` across account deletion,
decommissioning and restores. Each line is `persona:uid:gid`. The host
allocator reserves an available system UID/GID pair before creating the local
identity. Backups capture the full record as `env/persona-identities` and
record its capture status in the manifest. A corrupt or unreadable record
marks capture incomplete. The installed system capture unit already has read
access to root-protected data. Legacy user-mode capture reports an incomplete
snapshot if it cannot read the record. Backups predating the record remain
readable.

During host recovery, use the staged copy from the newest verified backup
that includes the record. Before provisioning on a replacement host, stop
persona provisioning and reconcile that copy with any reservations made
since the snapshot. Retain every issued reservation, including retired
personas, and resolve discrepancies and UID/GID conflicts before proceeding.
Keep the current record during in-place data recovery. A data restore leaves
the live reservation record alone.

On a fresh host, install the reconciled record in the resolved data
directory as a root-owned `0600` file before allocating any identities.
Use a root-controlled staging location and publish without overwriting an
existing record. For example, with `DATA_DIR` set to the verified Haven
data directory and `RECONCILED` pointing to the protected, reconciled copy:

```bash
sudo bash -eu -s -- "$DATA_DIR" "$RECONCILED" <<'RECOVER'
pending=$(mktemp -- "$1/.persona-identities.recovery.XXXXXXXX")
trap 'rm -f -- "$pending"' EXIT
install -o root -g root -m 0600 -- "$2" "$pending"
mv -T -n -- "$pending" "$1/.persona-identities"
[[ ! -e "$pending" ]]
RECOVER
```

Run the provisioner for each persona to recreate its reserved identity,
then run `--check` and follow the service-specific data recovery procedure.
For Canvas, use the recovered UID/GID in the protected stack environment
before restoring its state. The reservation record covers identities.

## Declared persona app data

System-mode capture copies every app directory under each reserved persona's
root, `$HAVEN_DATA_DIR/<persona>_data/<dir>`, to `files/personas/<persona>/<dir>`.
This includes Hermes `persona`, the shared `projects` folder and each app's
private directory, such as FileBrowser's `files`. It also includes the
directories of disabled apps. The standalone Canvas keeps its own capture above;
Agent Canvas as a persona app (`canvas`, #564) is an ordinary app directory. The root
helper pauses running persona containers for the copy and resumes them
afterwards. The manifest's `persona_capture` line and the
`event=persona_capture` log entry record the status, the persona names and
whether the copy was `paused` or `online`. Unexpected names, symlinks or
ownership mark the run incomplete. The copy omits `node_modules/`,
`__pycache__/` and `.cache/` directories. Snapshot files do not record owners.
The root-owned `.secrets` directory (for example Canvas's settings-encryption key)
is captured too, as `files/personas/<persona>/.secrets`. The FileBrowser password
copies that earlier releases kept there are left out
([#695](https://github.com/jimbobsyouruncle/haven/issues/695)); snapshots made before
that keep theirs until they expire, and the password in them no longer works. Restore it as
root-owned, not as the persona (see the loop below).
`env/persona-identities` supplies the UID/GID for a restore. Secrets an app
keeps in its own directory, such as Hermes's `.env`, are inside the encrypted
snapshot, so restore them only into the same persona.

**Encrypted personas (ADR-0011).** Capture reads each persona's state through
the root key tool before copying. An unlocked encrypted persona is captured as
plaintext, protected by the restic repository encryption, and the snapshot
holds no fscrypt key material. A persona whose key is absent (locked), or
whose state cannot be verified, is not copied at all: no encoded names and no
ciphertext. An unlocked encrypted persona is also skipped, as `unstaged`, when
staging is not encrypted with its key present (see [Encrypted staging](#encrypted-staging)). The run is incomplete, the manifest's `persona_skipped` line and
the `event=persona_capture` entry (`skipped=`) name the persona, and doctor
reports the incomplete capture. Fix the unlock (`systemctl status
haven-persona-keys`), then run a new backup. To restore an encrypted persona
onto any Pi, provision it afresh there with the host marker present, so it gets
a new key wrapped by that Pi's OTP key, confirm
`sudo python3 -IB ./scripts/persona-keys.py status research "$HAVEN_DATA_DIR/research_data"`
prints `encrypted`, then use the copy steps below into the new encrypted
directory. No key is restored and none is needed.

A full `restore.sh` leaves persona directories untouched and does not download
them: it excludes `files/personas`, so no persona data lands in the unencrypted
`.restore-work` directory (it stops if a persona tree arrives anyway). To restore one
persona selectively, restore its subtree into a scratch directory **inside that
persona's own directory**, which is encrypted with the persona's key, never into
`.restore-work` or any other unencrypted place. Stop the persona, then copy it back
with the reserved owner. Remove the scratch directory before the provisioner
check, which rejects unexpected names. For example, as root, for persona
`research` with reserved `UID:GID` from `--check`, and the restic repository
environment from [restoring](#restoring):

```bash
# The persona must print "encrypted" (unlocked), or "unencrypted" on a host without encryption.
sudo python3 -IB ./scripts/persona-keys.py status research "$HAVEN_DATA_DIR/research_data"
SCRATCH="$HAVEN_DATA_DIR/research_data/.restore-scratch"
sudo install -d -m 0700 -o 0 -g 0 -- "$SCRATCH"
restic restore SNAPSHOT_ID --target "$SCRATCH" --include '/**/files/personas/research'
sudo ./scripts/persona-hermes.sh down < /etc/haven/personas/research.env
src=$(find "$SCRATCH" -type d -path '*/files/personas/research' -print -quit)
# Root-only secrets: restore only the root-owned record (Canvas's settings-encryption
# key), owned by root. The provisioner below re-renders the persona-owned file from
# it. Without the Canvas key record, stored Canvas provider credentials cannot be
# read. An old FileBrowser password record in a snapshot is not needed.
if [ -d "$src/.secrets" ]; then
  install -d -m 0700 -o 0 -g 0 -- "$HAVEN_DATA_DIR/research_data/.secrets"
  if [ -f "$src/.secrets/canvas-settings-key" ]; then
    rsync -a --chown=0:0 --chmod=Du=rwx,Dgo=,Fu=rw,Fgo= -- \
      "$src/.secrets/canvas-settings-key" "$HAVEN_DATA_DIR/research_data/.secrets/"
  fi
fi
for dir in "$src"/*/; do
  name=$(basename "$dir")
  rsync -a --chown=UID:GID --chmod=Du=rwx,Dgo=,Fu+rw,Fgo= -- "$dir" "$HAVEN_DATA_DIR/research_data/$name/"
done
rm -rf -- "$SCRATCH"
sudo ./scripts/provision-persona.sh --declaration --check < /etc/haven/personas/research.env
sudo ./scripts/persona-hermes.sh reconcile < /etc/haven/personas/research.env
```

The copy merges into the live directories and does not delete newer files.
To return a directory exactly to the snapshot, move the live directory aside
first and recreate it with `provision-persona.sh --declaration`. Restore a
persona's data only into that persona. The scratch copy was removed above.

### Encrypted staging

The capture stages a plaintext copy of every unlocked persona before the upload.
So that this copy cannot outlive the persona on flash storage (ADR-0011,
amendment of 2026-12-22, #561), `/var/lib/haven-backup/.backup-staging` is an
fscrypt directory under a new random key for each run:

1. `backup-staging.sh prepare` (root, before the capture pauses anything)
   refuses while an upload is active, clears any leftover, creates the directory
   and hands it to `haven-backup`. The key exists only in kernel memory. It is
   never written, wrapped, logged or put in an argument or the environment, so a
   reboot also makes a leftover unreadable. Only the key's public identifier is
   recorded, in the root-owned `/run/haven-backup-control/staging`.
2. `backup.sh --stage-only` reuses that directory and copies an encrypted persona
   only into it. If staging is not encrypted with its recorded key present
   (the filesystem lacks `encrypt`, the key is gone), the persona is skipped as
   `<persona>:unstaged` in `persona_skipped`, the run records
   `persona_staging_<state>` as an incomplete reason, and everything else is
   still backed up. A manual `backup.sh` run follows the same rule. An upload
   refuses an encrypted staging directory whose key is gone.
3. `haven-backup-cleanup.service` (root; the only privileged backup unit, with
   `CAP_SYS_ADMIN`, `CAP_DAC_OVERRIDE` and `CAP_DAC_READ_SEARCH`, no network and
   no credentials) removes the recorded key for all users, deletes the tree
   without following symlinks or crossing a mount, and confirms the key is gone.
   It only checks `/run/haven-backup-control` (root-owned, mode `0700` or `2750`)
   and never changes it: the unit's `RestrictSUIDSGID=yes` refuses any `chmod`
   that sets the setgid bit, even for root (#575). `prepare` creates the
   directory. Running it again after a failure removes the leftover record and
   confirms the key is absent. `doctor.sh` warns when the unit is failed or a
   record outlives its run.
   systemd starts it after the upload succeeds (an incomplete capture counts as
   success), after the upload unit's own retries are used up, and after a failed
   capture. It does nothing while a capture or upload is active or waiting to
   retry, so the staged data survives retries and a newer run is never touched.
   Look in its journal: `journalctl -u haven-backup-cleanup.service -n 20`.

If a leftover remains (the cleanup could not finish), the next nightly capture
clears it first, and doctor warns. To clear it now with no backup running:
`sudo systemctl start haven-backup-cleanup.service`.

Staging must be on an ext4 filesystem with `encrypt` enabled, the same one that
holds the encrypted personas: `findmnt -no SOURCE,FSTYPE -T /var/lib/haven` and the
same for `/var/lib/haven-backup` should print the same line. Plaintext from backups
made before this change may survive in flash.
