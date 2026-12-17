# ADR-0009 — Owner-only web admin console and host agent

**Status:** Approved by the owner on 2026-12-16. It records the decision in
[epic #345](https://github.com/jimbobsyouruncle/haven/issues/345). The owner
explicitly approved the socket mount, no password re-entry, and the existing
Haven login for the admin route (see [Accepted risk](#accepted-risk)). Nothing
here is implemented, deployed or verified.
**Related:** [ADR-0008](0008-persona-runtime-isolation.md),
[ADR-0006](0006-installation-root.md),
[epic #294](https://github.com/jimbobsyouruncle/haven/issues/294) and the
[persona app guide](../../../persona-apps/GUIDE.md).

## Context

Managing personas needs SSH and root shell commands today. The owner wants a
browser console to create and manage personas and to open each persona's apps.
Matrix may later become the main interface. ADR-0008 rules out "a daemon,
orchestration control plane, application marketplace". This ADR makes one
narrow exception for the console. Every other ADR-0008 guardrail still applies.

## Decision

### Components and trust boundary

- **`haven-admin`** is a Compose service on a pinned image. It runs as a
  dedicated, non-reused unprivileged UID/GID that belongs to no persona. It has
  a read-only root filesystem, drops every capability and sets
  `no-new-privileges`. It has no Docker socket, host secrets, persona storage,
  `/etc/haven` access or published ports. It joins one internal network that
  Caddy also joins and has no internet egress. It serves the web UI and keeps no
  state of its own.
- **`haven-admin-agent`** is a root systemd service on the host. It listens only
  on a Unix socket and never on TCP. Its source is reviewed in this repository
  and installed by the existing deployment, like the other units.
- **Socket exposure.** The installer creates `${HAVEN_DATA_DIR}/admin-agent`
  owned by `root:<admin GID>` with mode `0750`. The agent creates its socket
  there with mode `0660`. Compose bind-mounts only that directory into
  `haven-admin`. The agent reads the caller's `SO_PEERCRED` and accepts only
  UID 0 (the CLI) and the admin UID. It refuses every other caller, including
  persona UIDs. This follows the [status backup socket](../../../status/README.md#private-backups-verification-socket)
  pattern in the opposite direction.
- **Trust consequence.** Anyone who controls `haven-admin`, or holds a valid
  `haven_auth` session from an allowed network, can perform every allowlisted
  operation. They cannot do more than that. The allowlist, input validation and
  the agent's own checks are the boundary, not the web app.

### Operation allowlist

A request is one JSON object of at most 4 KiB with a fixed `op` name and typed
fields. Unknown operations or fields, and malformed values, are refused before
anything runs. The agent runs fixed argument vectors with a cleared
environment and never through a shell. CLI and web therefore reach the same
scripts.

| Operation | Kind | Runs |
| --- | --- | --- |
| `list`, `status` | read | Declarations in `/etc/haven/personas`, `provision-persona.sh --declaration --check` and container state for each persona's Compose project |
| `create_persona` | write | Writes a new declaration, then the apply sequence below |
| `set_apps` (also enable and disable an app) | write | Changes `PERSONA_APPS`, then the apply sequence |
| `set_internet` | write | Changes `PERSONA_INTERNET`, then the apply sequence |
| `restart_app` | write | A narrow restart subcommand added to the persona launcher in its child issue |
| `disable_persona` | write | Sets `PERSONA_APPS=` as the CLI guide does. Storage, identity and network stay |
| `enable_persona` | write | `set_apps` with an app list the owner confirms |
| `reapply_routes` | write | `persona-routes.sh [PERSONA]` |
| `doctor` | read | `doctor.sh` |
| `deploy_status`, `backup_status` | read | The last deployment unit result and the backup state that `doctor.sh` already reads |
| `app_logs` | read | A bounded, redacted log subcommand added to the persona launcher in its child issue |

The apply sequence is the deploy-time one: stage the declaration, validate it,
replace the live root-owned `0600` file atomically, then run
`provision-persona.sh --declaration`, `persona-hermes.sh reconcile` and
`persona-routes.sh PERSONA`. A failed step stops the sequence and reports
failure. Following ADR-0006, there is no automatic rollback; the next apply or
deployment reconciles the declared state.

Where an operation has no script yet, its child issue adds a narrow subcommand
to the existing persona scripts, with tests. The agent never changes state
through Docker, Compose, Caddy or the firewall directly. The one exception is
the read-only container state query for `list` and `status`: a fixed
`docker ps --all` filtered to the persona's Compose project, the same query
`doctor.sh` makes (amended by the owner on 2026-12-17, issue #347). `app_logs` returns at most 200 lines
and 64 KiB for one validated persona app. It masks token-, key- and
password-shaped values. Masking is best-effort, so the output stays owner-only
and is never stored.

### Input validation

Persona names follow `persona_valid_name` in
[`scripts/lib/persona-reservations.sh`](../../../scripts/lib/persona-reservations.sh).
App names follow `APP_NAME` and the reviewed `persona-apps/<app>/` definitions
used by [`persona-app-check.py`](../../../scripts/persona-app-check.py).
Internet is the literal `true` or `false`. The agent applies these rules itself
and does not trust the web app's checks. The scripts then validate again. No
free text from a request reaches a shell, Compose file, Caddyfile or
declaration.

### Ingress

`admin.<TLS_DOMAIN>` is served inside the authenticated HTTPS wildcard site with
`trusted_only` (LAN and tailnet), `auth` (`forward_auth`) and `secure_headers`.
As with persona app routes, Caddy strips `haven_auth` and `Authorization` from
upstream requests. Persona routes always contain a hyphen
(`<persona>-<app>`), so they cannot collide with `admin`.

The `haven_auth` cookie is `SameSite=Lax` on the parent domain, so persona app
pages are same-site with the console. The cookie alone does not protect
against cross-site request forgery. Every state-changing request must therefore:

- be a `POST`;
- carry an `Origin` that equals `https://admin.<TLS_DOMAIN>` exactly;
- carry a valid CSRF token from the console page.

The console sends no CORS headers. As ADR-0008 requires, persona bridges must
not reach the host, Caddy or the admin network.

**Re-authentication.** The first release requires no password re-entry. No
operation deletes data, and `disable_persona` is reversible. It needs an
explicit confirmation step in the UI. The auth service has no re-authentication
endpoint today. A later operation that deletes data or exposes secrets would
need re-authentication and its own ADR amendment.

### Accepted risk

The admin route uses only the existing single-password Haven login and the
LAN/tailnet allowlist. Someone with a stolen `haven_auth` cookie on an allowed
network can therefore act as the owner within the operation allowlist. The
owner accepted this risk on 2026-12-16. Stronger authentication that stops a
cookie alone from impersonating the owner is deferred to later identity work
(HAVEN-ID-006). It is not part of epic #345.

### Concurrency and audit

One write operation runs at a time. The agent and `persona-reconcile.sh` share
one exclusive host lock. The agent tries it without waiting and returns `busy`
if it is held. The deploy-time reconcile waits for it. Read operations take no
lock.

The agent appends one JSON line per request to a root-owned `0600` log under
`${HAVEN_DATA_DIR}`. Each line records the time, the interface (`cli`, `web`,
later `matrix`), the caller's peer UID, the client address forwarded by Caddy,
the operation, the validated arguments and the result. It never records
secrets, request bodies beyond validated fields, log output or doctor output.
Restic backup must cover the log; the child issue that adds it verifies this.

### Matrix

The agent API is the only entry point for any later interface. A future Matrix
bot must use this socket and allowlist, with its own peer identity added by an
amendment. That bot needs its own ADR and security review. This ADR does not
authorize it.

### Out of scope

The console must not do any of the following:

- delete persona data, storage, identities or backups;
- run arbitrary images, commands, mounts, ports or unreviewed apps;
- create human accounts, RBAC or OIDC;
- read or edit host secrets, `.env` files or credentials;
- change firewall rules other than through `PERSONA_INTERNET`;
- change Haven core services or deployments.

A universal frontend is still out. The console links to the existing
`<persona>-<app>.<TLS_DOMAIN>` routes. It does not proxy apps.

## Consequences and verification

The CLI path stays as it is. Removing the console and the agent unit leaves
declarations in the same format and Haven working without them. Each child
issue proves its own part before merge, with offline tests at least:

- the agent refuses unknown operations, extra fields, invalid names and callers
  other than UID 0 and the admin UID;
- state changes are refused without the exact `Origin` or a valid CSRF token;
- a held lock returns `busy`;
- audit lines contain no secret-shaped values.

Runtime verification after deployment must show the following:
`haven-admin` runs without the Docker socket, secrets or capabilities; a
persona container cannot reach the admin route or the socket; an
unauthenticated or off-network request is refused. Doctor provides diagnostics,
not security assurance.
