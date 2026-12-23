# Persona app definitions

To create and run a persona, see the [operator guide](GUIDE.md).

Each directory here is one reviewed application that a declared persona can
enable with `PERSONA_APPS`. Adding a compatible app needs a new directory and a
normal pull request. It needs no change to Haven's provisioning, launcher,
firewall, Caddy, backup or deployment code. Reviewers still check each new app
for compatibility and security before merging it.

## Contract

`persona-apps/<app>/compose.yml` defines exactly one Compose service named
`<app>`. App names use lowercase letters, digits and hyphens, start with a
letter and have at most 16 characters. `persona` and `projects` are reserved.
Relative paths resolve from `persona-apps/`, so FileBrowser uses
`./files/filebrowser.yaml`.

| Setting | Requirement |
| --- | --- |
| Image | A digest-pinned `image:` or a `build:` whose context is inside this checkout, without build secrets, SSH or extra contexts |
| Identity | `user: "${PERSONA_UID}:${PERSONA_GID}"`, `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]` |
| Restart | `restart: "no"`. The launcher starts apps only after it has verified the firewall |
| Network | Only the external `persona` network named `${PERSONA_NETWORK}`. No published ports and no host, container or other networks. Only an app with a [browser route](#browser-routes) sets an `ipv4_address`, its reserved one |
| Persona storage | Bind `${PERSONA_DATA_DIR}/projects` (the shared folder) and the app's own private directory `${PERSONA_DATA_DIR}/<app>` with `create_host_path: false`. Hermes keeps its established `persona` directory |
| App settings | Optional read-only bind of files inside the app's own `persona-apps/<app>/` directory |
| App secrets | Optional read-only bind of a file the provisioner rendered for the persona, `.secrets/<app>-config.yaml` or `.secrets/<app>-env`. The launcher passes its path as `PERSONA_<APP>_CONFIG` or `PERSONA_<APP>_ENV`. The file belongs to the persona UID, has mode 0400 and sits in the root-only `.secrets` directory. Another app's file, a root-only record and any link are refused |
| Other | `environment`, `command`, `entrypoint`, `healthcheck`, resource limits, `tmpfs` and internal `expose` are allowed. `sysctls` are not: persona networks have IPv6 off already (`persona-firewall.py` creates them with `--ipv6=false` and refuses one that has it), so an app needs none. Apps on the same persona bridge can reach each other's internal ports |

The launcher checks the effective `docker compose config` before it changes
the firewall or any container. It rejects privileged mode, added capabilities,
devices, supplementary groups, the Docker socket, host namespaces, published
ports, named volumes, fixed container names, `env_file`, `include`, `extends`,
secrets and configs. It also rejects any mount of another persona, another
app's private directory, the persona root or a host path. Rejections name the
app and the setting, never its value.

### Browser routes

An app with a WebUI can declare one authenticated HTTPS route in a reviewed
`persona-apps/<app>/route` file:

```
host=sample slot=3 port=8000
```

- `host` is the hostname label, `[a-z][a-z0-9]{0,15}` without hyphens, so
  `https://<persona>-<host>.<TLS_DOMAIN>` names one persona and app only.
- `slot` (2 to 7) picks the app's reserved address in the persona's `/28`.
  Each UID owns `10.231.64.0/18` + 16 × UID. Docker assigns other containers
  from the upper half, so they cannot take a route address.
- `port` is the one WebUI port. The persona firewall admits only Haven's proxy,
  and only on this port. Other personas and the host cannot reach it.

The app joins the persona network at `${PERSONA_<APP>_IP}`, for example
`PERSONA_SAMPLE_WEB_IP`, with the app name in upper case and hyphens as
underscores. Its `expose` may list only the route port. The launcher refuses
an address for an app without a route, a routed app off its address, and two
enabled apps that share a host or slot. Hosts and slots must be unique across
reviewed apps.

The launcher prints `import persona_app PERSONA HOST ADDRESS PORT` for each
route, and `scripts/persona-routes.sh` writes those lines to the persona's
Caddy route file from the same derivation. Caddy imports it behind the Haven login, strips Haven's cookie and the
`Authorization` header before the app, and drops any Haven cookie the app tries
to set. FileBrowser uses `host=files slot=2 port=8080`, the Hermes WebUI
`host=hermes slot=4 port=8501` and Agent Canvas `host=canvas slot=5 port=8000`; Hermes' gateway API port and Canvas's Agent Server port (18000) are never routed. The older
`persona_files` import keeps working for its hostname but needs the new address.

Persona state survives when apps are stopped, updated or disabled. Disabling an
app removes its container and keeps `${PERSONA_DATA_DIR}/<app>`. The provisioner
creates the app's private directory, and backups capture every directory under
the persona root. See [declaring a persona](../deploy/README.md#declaring-an-additional-persona).

`sample-web` is a minimal synthetic app that shows the pattern: one reviewed
definition, a pinned image and a read-only bind of the shared folder.

## Writable paths and host plaintext (#398)

fscrypt (ADR-0011) covers only `<persona>_data`. Anything an app writes
elsewhere lands unencrypted on the host. Each reviewed app lists where it
writes. Durable state belongs only in the mounted persona directories.

| App | Root filesystem | Durable state (mounted, encrypted with the persona) | Other writable paths | Status |
| --- | --- | --- | --- | --- |
| `sample-web` | read-only (`read_only: true`) | none; `projects` is mounted read-only | none (no bytecode: `PYTHONDONTWRITEBYTECODE`) | Done |
| `files` (FileBrowser Quantum) | writable | `projects` at `/folder`, `files` at `/home/filebrowser/data` | the image's own paths (temp files, and its database if the config places it outside `/home/filebrowser/data`) | **Exception**: not made read-only. A read-only root plus `tmpfs` needs a run of the pinned image to find every path; this was not shown offline, so it is not guessed. |
| `canvas` (Agent Canvas) | writable | `canvas` at `/persona` and at `/home/openhands/.openhands` (the same directory, because the bundled client sends absolute default workspace paths under the second one), `projects` at `/projects` | the image's own paths (caches, temp files) | **Exception**: not made read-only, as for the other bundled apps. The CI smoke (`scripts/test-canvas-persona-smoke.sh`) runs the pinned image as the persona UID with no capability. |
| `hermes` | writable | `persona` at `/root/.hermes`, `projects` at `/root/workspace` | caches and temp files outside those mounts; see [the Hermes write inventory](../docs/haven/hermes-profile-write-inventory.md) for what it writes under its profile | **Exception**: same reason. The WebUI and terminal write in many places. |

Every reviewed app also sets, in its `compose.yml`:

- `logging: {driver: local, options: {max-size: 10m, max-file: "3"}}`, so
  container logs under `/var/lib/docker` keep at most about 30 MB each.
  Docker removes a container's log with the container. Persona delete (#410)
  must also confirm that no log remains.
- `ulimits: {core: 0}`, so a crashing app writes no core dump into its
  container layer.

A new app should do the same and should prefer `read_only: true` with `tmpfs`
for scratch paths once a run of its pinned image shows which paths it needs.
`doctor.sh` reports swap type and core-dump storage on the host; it changes
nothing. Host steps (swap off or zram only, `Storage=none` in
`coredump.conf`) stay with the owner.
