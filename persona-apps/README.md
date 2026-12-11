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
| Network | Only the external `persona` network named `${PERSONA_NETWORK}`. No published ports and no host, container or other networks |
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

The existing FileBrowser companion keeps the only approved WebUI ingress: its
reserved address and the `persona_files` Caddy route. Other apps cannot reserve
an address. A new authenticated WebUI route needs a separate, owner-approved
firewall and Caddy change.

Persona state survives when apps are stopped, updated or disabled. Disabling an
app removes its container and keeps `${PERSONA_DATA_DIR}/<app>`. The provisioner
creates the app's private directory, and backups capture every directory under
the persona root. See [declaring a persona](../deploy/README.md#declaring-an-additional-persona).

`sample-web` is a minimal synthetic app that shows the pattern: one reviewed
definition, a pinned image and a read-only bind of the shared folder.
