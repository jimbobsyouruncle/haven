# Hermes per-profile write inventory (#365, step 1)

**Status:** Draft for owner review. This is the first deliverable of
[#365](https://github.com/jimbobsyouruncle/haven/issues/365) under
[ADR-0010](adr/0010-secret-guard-integrity.md). No layout has changed. Nothing
here is deployed or runtime-verified. On 2026-12-18 the owner chose option B
(the `/etc/hermes` managed layer) over option A in
[#392](https://github.com/jimbobsyouruncle/haven/issues/392), partly on these
findings; see ADR-0010's current decision.

## Pins and method

| Component | Pin | Source |
| --- | --- | --- |
| Hermes agent (CLI, gateway, agent core) | `3d0a61ac94e1181985177fdd975c4efeb478e9b7` plus `hermes/patches/0001-kanban-prompt-body-chars.patch` | `HERMES_COMMIT` in [hermes/Dockerfile](../../hermes/Dockerfile) |
| Hermes WebUI (PID 1, hosts chats and tools) | `1e2e4dde6520e5d96bb5b20dfb2f65aa890eeb5e` | `HERMES_WEBUI_COMMIT` in [hermes/Dockerfile](../../hermes/Dockerfile) |

**Method: static reading of the public upstream source at these two commits.**
No Hermes code was run, and no live profile data, host or container was read.
The issue asks for synthetic fixtures or a scratch container. Neither was
available to this task (no container runtime). Every claim below is therefore
a source reading. The items marked **Confirm** must be observed in a scratch
container built from the pinned image before any layout change relies on them.
Upstream file references are relative to each repository at its pin.

A pin bump invalidates this inventory. Redo it for the new commits.

## How Hermes finds a profile

- `HERMES_HOME` is `/root/.hermes`, the `hermes_data` bind mount
  ([hermes/docker-compose.hermes.yml](../../hermes/docker-compose.hermes.yml)).
- **The `default` profile's home is `HERMES_HOME` itself, not
  `profiles/default/`.** `get_profile_dir("default")` and
  `resolve_profile_env("default")` return the root
  (`hermes_cli/profiles.py`). Named profiles live at `profiles/<name>/`.
- The gateway starts as `-p default` (image `CMD`), and the WebUI serves the
  default profile unless a chat selects another. So the default profile's
  `config.yaml`, `.env`, `state.db` and the rest sit directly in `hermes_data/`.
- `install.sh` (`install_secret_guard_hook`) and
  `scripts/lib/secret-guard-integrity.sh` walk `profiles/*/`. A
  `hermes -p default config ...` call reads and writes the **root**
  `hermes_data/config.yaml`, not `profiles/default/config.yaml`.

## Inventory

"Runtime" means the Hermes runtime uid (HAVEN_UID) inside `hermes-agent`.
"Setup" means a step that only an operator or `install.sh` runs. Paths are
relative to a profile home (`hermes_data/` for default,
`hermes_data/profiles/<p>/` for a named profile) unless they start with
`hermes_data/`.

### Files directly in the profile home

Almost all are written with temp-file-then-rename beside the target
(`utils._atomic_write` in the agent, `api/paths.py` in the WebUI), so the
writer needs **write permission on the profile home directory itself**, not
only on the file.

| Path | Written by | When | Class |
| --- | --- | --- | --- |
| `config.yaml` | `save_config` (`hermes_cli/config.py`): `hermes config set`, setup wizards, tools/MCP/memory/provider settings, fallback, plugins, dashboard and web routers, `tools/approval.py` (permanent command approvals). WebUI: model default/provider and base URL per profile (`api/profiles.py`), `/reasoning`, onboarding, provider cleanup (`api/providers.py`). | Any in-app settings change; some approvals mid-chat | Runtime-writable |
| `.env` | `save_env_value`/`remove_env_value`, `sanitize_env_file` on every `.env` load (`hermes_cli/env_loader.py`); WebUI Settings > Providers | Provider key changes; normalised at startup | Runtime-writable |
| `auth.json`, `auth.lock`, `.anthropic_oauth.json`, `google_token.json`, `mcp-tokens/` | Provider and OAuth logins, token refresh | Runtime | Runtime-writable |
| `shell-hooks-allowlist.json` (+ `.lock`) | `agent/shell_hooks.py` `_record_approval`, `revoke`; dashboard `web_routers/ops.py` | Hook consent | Runtime-writable (see consent below) |
| `state.db`, `-wal`, `-shm`, `kanban.db`, `memory_store.db`, `response_store.db`, `projects.db` | Session, kanban, memory and response stores | Every turn | Runtime-writable |
| `gateway.pid`, `gateway.lock`, `gateway_state.json`, `gateway.sock`, `processes.json`, `channel_directory.json`, `.restart_notify.json`, `serve_restart_pending` | Gateway lifecycle | Gateway start, stop, restart | Runtime-writable (default profile; the only gateway) |
| `context_length_cache.yaml`, `.update_check`, `.update_*`, `.hermes-update-*` | Caches and updater state (the updater is external in this image) | Runtime | Runtime-writable |
| `SOUL.md`, `profile.yaml`, `.no-bundled-skills` | Profile create, persona edits in-app | Profile setup; SOUL can be edited in-app | Runtime-writable today; could be setup-only |
| `active_profile` | `hermes profile use` (default home only) | Operator | Setup-only in Haven (the CMD pins `-p default`) |

### Subdirectories of the profile home

Created by `ensure_hermes_home` on every `load_config()` if missing:
`cron`, `sessions`, `logs`, `logs/curator`, `memories`, `pairing`, `hooks`,
`image_cache`, `audio_cache`, `skills` (`_HERMES_HOME_SUBDIRS`,
`hermes_cli/config.py`). Profile create also seeds `skins`, `plans`,
`workspace`, `home` (`_PROFILE_DIRS`, `hermes_cli/profiles.py`).

| Path | Content | Class |
| --- | --- | --- |
| `sessions/`, `memories/`, `logs/`, `cron/`, `pairing/`, `plans/`, `checkpoints/`, `state-snapshots/`, `backups/`, `cache/`, `image_cache/`, `audio_cache/`, `attachments/`, `pastes/`, `terminal-sessions/`, `pending_messages/` | Chat history, memory, logs, scheduled jobs, platform pairing, snapshots, caches, uploads | Runtime-writable |
| `skills/`, `skins/`, `plugins/`, `plugin-data/` | Bundled-skill seeding and sync, in-app skill create/edit (`tools/skill_manager_tool.py`), plugin install and plugin state | Runtime-writable |
| `hooks/` | Created empty by `ensure_hermes_home`. Not the guard's directory. | Runtime-writable (created by runtime) |
| `home/`, `workspace/` | Per-profile tool `HOME` and scratch area | Runtime-writable |
| `bot-desktop/`, `browser-profile/` | Browser and desktop tooling state, if those tools are used | Runtime-writable |
| `agent-hooks/` | Haven's guard (`install.sh`), root-owned `0755` | Setup-only (root) |

### Paths only in `hermes_data/` (the bind-mount root)

| Path | Written by | Class |
| --- | --- | --- |
| `profiles/` | Profile create/delete/rename (`hermes profile`, WebUI and dashboard profile routes) | Runtime-writable today |
| `profiles/.deleted/` | Profile delete tombstones | Runtime-writable today |
| `webui/` (`HERMES_WEBUI_SERVER_CWD`, WebUI `STATE_DIR`): `settings.json` (incl. login `password_hash`), `sessions/`, `workspaces.json` | WebUI | Runtime-writable |
| `opt-leases/` | Image `CMD` creates lease targets at start; dependency leases (Dockerfile) | Runtime-writable |
| `workspace/` | Also mounted at `/root/workspace` | Runtime-writable |

## Findings that bear on option A

These change what option A has to do, or whether it is enough. They are
reported for the owner's decision and are **not** acted on here.

1. **The bind-mount root is the default profile's home.** ADR-0010 requires
   every ancestor of the guard and of `config.yaml` to be non-writable by the
   runtime. For the default profile that ancestor is `hermes_data/` itself,
   where Hermes writes `state.db`, `.env`, `auth.json`, gateway state and its
   atomic temp files. Root-owning it breaks the default profile unless
   `HERMES_HOME` moves (for example to a runtime-owned subdirectory under a
   root-owned mount root), which changes the container path in every existing
   hook declaration and consent entry.
2. **Root-owned `config.yaml` blocks in-app settings.** Agent writes fail
   (temp file beside the target). WebUI writes fall back to an in-place write
   only if the file itself is writable, otherwise raise. Model switching,
   provider settings, tool and MCP toggles, `/reasoning` and permanent command
   approvals would all fail with a permission error in that profile.
3. **A root-owned config layer exists at this pin.** Hermes has a "managed
   scope" (`hermes_cli/managed_scope.py`): `/etc/hermes/config.yaml` and
   `/etc/hermes/.env`, enforced by file permissions, overlaid on every
   profile's config after user expansion, winning per leaf (a list such as
   `hooks.pre_tool_call` is replaced whole), and stripped from user saves.
   ADR-0010 rejected option B because "Hermes has no known root-owned
   declaration layer". That premise does not hold at this pin. It is
   fail-open on a parse error. **Confirm** in a scratch container that a
   managed `hooks.pre_tool_call` (and `hooks_auto_accept`) is honoured by the
   gateway and the WebUI.
4. **Consent is keyed on `(event, command)` only.** `_is_allowlisted` ignores
   the recorded `script_mtime_at_approval`; `hermes hooks list/doctor` only
   report mtime drift. A redeploy that keeps the guard at the same container
   path keeps consent. Moving the guard, or moving `HERMES_HOME`, changes the
   command string and needs fresh consent in every profile.
5. **Personas.** `persona-apps/hermes/compose.yml` binds
   `<persona>_data/persona` at `/root/.hermes`, so item 1 applies to each
   persona runtime in the same way.

## What a scratch container must still confirm

Before any layout change, from the pinned image with synthetic profiles only:

- Run a WebUI chat and a gateway turn with a tool call; record which file
  writes happen under the profile home (for example with `inotifywait -r` or
  `strace -f -e trace=file`).
- Make `config.yaml` root-owned and repeat an in-app model change and
  `hermes config set`; record the error surfaced.
- Declare the guard in `/etc/hermes/config.yaml` only; check the gateway and
  WebUI register it, with and without `hooks_auto_accept` there.
