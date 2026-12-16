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
| Other | `environment`, `command`, `healthcheck`, resource limits, `tmpfs` and internal `expose` are allowed. Apps on the same persona bridge can reach each other's internal ports |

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
to set. FileBrowser uses `host=files slot=2 port=8080` and the Hermes WebUI
`host=hermes slot=4 port=8501`; Hermes' gateway API port is never routed. The older
`persona_files` import keeps working for its hostname but needs the new address.

Persona state survives when apps are stopped, updated or disabled. Disabling an
app removes its container and keeps `${PERSONA_DATA_DIR}/<app>`. The provisioner
creates the app's private directory, and backups capture every directory under
the persona root. See [declaring a persona](../deploy/README.md#declaring-an-additional-persona).

`sample-web` is a minimal synthetic app that shows the pattern: one reviewed
definition, a pinned image and a read-only bind of the shared folder.
