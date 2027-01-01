# ADR-0008 — Persona runtime, host filesystem, and secret isolation

**Status:** Approved owner requirement (2026-11-19), clarified for coding tasks (2026-11-22). Implemented and deployed through epic #294 and the admin console (ADR-0009); runtime enforcement is only partly verified. See [Implementation status (2026-12-22)](#implementation-status-2026-12-22-556) for what is implemented, deployed, verified and unproven. *History: until 2026-12-22 this line read "Implementation and runtime enforcement are unverified." The text below is kept as written, and the sections it dates to 2026-11 are history.*
**To be amended by [ADR-0016](0016-multi-user-login.md)** (2026-12-30) when its epics are built: one owner login for every persona gives way to an owner for each persona.
Until then this text describes what runs.
**Related:** [HAVEN-SEC-012](../DECISIONS.md), [ADR-0001](0001-project-scoped-coder.md), [ADR-0002](0002-persona-credentials.md), [ADR-0003](0003-ciso-persona.md), and the [architecture](../ARCHITECTURE.md).

## Isolation boundary

A **persona definition** supplies reusable behavior, instructions, skills and configuration. Haven's trusted control plane grants access independently of that definition. A **persona runtime environment** enforces isolation between persistent personas through dedicated application containers, a Unix identity, private storage and secrets.

Each persistent persona must have a dedicated unprivileged Unix UID/GID on the Haven host. Different personas must have distinct host UIDs and GIDs that are never reassigned to another persona. Every application container belonging to one persona may use that same UID/GID and share designated storage. The security boundary is the persona runtime. A compromised application may expose any resources accessible to that persona identity. This is an accepted tradeoff. Narrow application mounts where practical and use ordinary ownership and permissions rather than adding per-application identities or complex ACLs.

Each persona owns an isolated persistent tree. Default private directories to mode `0700` and sensitive files to `0600`, or equivalently restrictive permissions. A persona container may mount only the private storage authorized for its own persona. Prohibit mounts of another persona's private storage, including read-only mounts. Deny privileged host access, container-management sockets, broad host mounts, privilege escalation and unnecessary Linux capabilities. Cross-persona network access is denied by default. Access to shared services requires explicit, narrowly scoped authorization.

A persona's passwords, tokens, API keys and other secrets must be inaccessible to every other persona through mounts, environment files, images, logs, shared configuration and management interfaces. Keep infrastructure credentials outside persona mounts. Trusted provisioning and backup/restore services may access only what their operational role requires. Backups and restores must preserve ownership, access controls, applicable encryption keys and persona separation. [ADR-0002](0002-persona-credentials.md) governs proposed credential delivery and lifecycle.

Project authorization and human user privacy remain independent of persona instructions. Under the owner-approved revision of [ADR-0001](0001-project-scoped-coder.md), coding applications and tasks within a persona may share that persona's Unix identity, authorized checkouts, storage and credentials; no universal per-task worker or per-repository sandbox is required. Sensitive projects that must not share these resources belong in separate persona runtimes. Fine-grained GitHub tokens or deploy keys restrict remote repository permissions but do not isolate files already accessible to the persona UID. Stronger task-level isolation is required only where users or tasks must be mutually separated within a persona. Human users sharing a persona retain independently authorized private data and conversations; a shared Unix identity alone does not enforce that privacy. Shared application storage or services handling user-private data must independently authorize access.

## Applications and access

A persona may have any number of applications. Examples include Financial Planner with Hermes and Obsidian or another knowledge base, Graphic Designer with Hermes and ComfyUI, Developer with Hermes and Agent Canvas, and CISO with Hermes and authorized security tools.

Applications may keep their native WebUIs behind Haven's existing Caddy reverse proxy and planned identity architecture. Use flat persona-service hostnames such as `finances-hermes.daemonhub.dev`, `finances-notes.daemonhub.dev`, `designer-comfyui.daemonhub.dev` and `developer-canvas.daemonhub.dev`. These names are illustrative. Require authentication and authorization for each persona/service and prevent bypass through direct backend access, internal networks or spoofed identity headers. A universal frontend is unnecessary.

The Matrix design uses a shared, non-federated Synapse homeserver and Matrix Authentication Service. Each Hermes persona may connect to its own authorized private rooms with an independent bot account, credentials and device/encryption state. Enforce room authorization and Haven's trusted authorization checks independently. Preserve E2EE where applicable and review public-facing Matrix and OIDC routes. [ADR-0015](0015-matrix-chat.md) (2026-12-27) details this design and amends it: no Matrix Authentication Service at first, no public route, and one firewall opening to the Matrix server for each connected persona.

Personas may use authorized inference services, including RunPod, under Haven's existing classifications and routing policy. Every model operation involving restricted content must use the approved dedicated RunPod deployment and fail closed. ComfyUI and other media applications may require contracts distinct from the current vLLM interface. Image-generation support in the current RunPod worker is unverified.

## Implementation and verification

*History (2026-11 wording, kept; superseded by the [status section](#implementation-status-2026-12-22-556) at the end of this ADR).*

The repository currently defines one Hermes service with a configurable host UID/GID and a single `hermes_data` bind tree. It also defines Caddy routing and a single-user forward-auth gate. Persona runtime isolation, persona-aware OIDC authorization, Matrix integration and additional persona services remain target functionality. Reuse Compose, pinned images and existing routing. Host paths, secret transport, service sizing and migration sequencing require implementation review. This decision requires no new orchestrator or secrets platform.

- Inventory legacy profile data and credential consumers without collecting secret values. Preserve CISO digest continuity under [ADR-0003](0003-ciso-persona.md). Review rollback before any separately approved migration.
- Verify effective UID/GID, storage modes, mounts, supplementary groups, capabilities, sockets and secret delivery. Test that each persona can use its own resources and cannot traverse, read, write or mount another persona's storage, including through symlinks, ACLs or volumes.
- Test unauthorized persona/service requests and direct backend access, independent user privacy, persona-scoped repository permissions and cross-persona project access. Test optional task boundaries only where configured, and Matrix room authorization when enabled.
- Verify backup and restore isolation, functional continuity and effective controls after recreation or relevant image/configuration changes. Record runtime evidence before marking implementation complete.

## Incremental implementation decision — single-owner persona MVP (2026-11-26)

**Owner-approved scope; implementation not yet complete.** *(History, 2026-11-26: the epic closed on 2026-12-18.)* Implement the isolation model through [epic #294](https://github.com/jimbobsyouruncle/haven/issues/294), beginning with only the existing Haven owner login and existing authenticated HTTPS. This is **not** a decision to eliminate independent human-user authorization from the eventual multi-user design: persona-aware user login/RBAC and OIDC are postponed to a separate phase. Do not represent shared owner authentication as multi-human separation.

Reuse the existing `scripts/provision-persona.sh` stable UID/GID reservation and private storage roots, Docker Compose and systemd deployment, existing Caddy proxy and firewall, and Restic backup. Provide a minimal declarative mechanism for enabling a persona and its services; do not introduce a daemon, orchestration control plane, application marketplace, generic secret broker or per-application identities. Multiple services in a persona share that persona's unprivileged Unix UID/GID and **only** its explicitly mounted private storage. Its internal network may be shared within the persona, while cross-persona private networking, mounts, credentials and host-management access remain denied by default. Public internet access follows the networking decision below.

[ADR-0009](0009-web-admin-console.md) defines the one exception to "no daemon, orchestration control plane": the owner-only web admin console and its root host agent. The rest of this paragraph still applies to the console.

Expose each approved native WebUI behind existing authenticated Caddy HTTPS on a flat `<persona>-<service>.<TLS_DOMAIN>` name. Enforce backend non-bypass and service boundaries; single-owner authentication does not imply a new RBAC platform. Existing persona data and deployments should not be migrated merely to add new personas. Backup/deploy/doctor should reuse their existing paths and report actual coverage, not add blanket CI or scheduled test frameworks.

**Verification proportionate to change:** use two disposable personas for a representative positive same-persona file exchange and denied peer file/service access, verify service identity/mount/privilege and authenticated access, and retain data through one recreation and the existing backup capture. Reuse prior qualified CI, ARM64 and restore evidence; do not repeat unrelated fleet or full-system rehearsals. Capture unverified restrictions as limits, not claims. Matrix, multi-human login, protected restricted RunPod mode, full Canvas/Hermes delegation and specialized ComfyUI inference are separate future capabilities.


## Persona network decision (2026-11-27)

Each persona uses one routable Docker bridge. Containers on the same bridge
can communicate freely. The operator-reviewed declaration persists
`PERSONA_INTERNET`, which defaults to `true` and allows public IPv4 via the
host uplink. When it is `false`, Haven's firewall denies internet traffic
and still permits explicitly configured Caddy ingress and established replies.
Changing the setting retains persona state, identity, and bridge addressing.
The launcher verifies firewall rules before starting persona containers.

Use the existing Docker and Haven host firewall model. Deny traffic between
personas and block host gateways, other Docker bridges and published port
bypass. Apply and verify the boundary before starting any persona workload.
[#296](https://github.com/jimbobsyouruncle/haven/issues/296) introduces the
network and private Hermes service without published ports.
[#297](https://github.com/jimbobsyouruncle/haven/issues/297) owns authenticated
proxy ingress and must preserve the peer and backend denials, including with
internet enabled. Keep Docker socket access, privileged execution,
infrastructure credentials and peer storage outside persona containers.

### Network setting decision (2026-12-22, #567)

The owner decided that each persona has exactly one of four network settings,
and that they cannot be combined: **Internet**, **LAN only**, **Tailscale only**
or **Off**. The setting belongs to the persona and every app in it follows it.
It is still declared in `PERSONA_INTERNET`: `true` is Internet, `false` is Off
(both with the same access as before, so no existing declaration changes), `lan`
is LAN only and `tailscale` is Tailscale only.

| Setting | Reaches | Does not reach |
| --- | --- | --- |
| Internet | Public IPv4 only, as before | LAN, Tailscale |
| LAN only | `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16` | Internet, Tailscale |
| Tailscale only | `100.64.0.0/10` | Internet, plain LAN addresses |
| Off | Nothing outside the persona | Everything |

Haven's own Docker networks use RFC 1918 addresses, so an address range alone is
not enough. The firewall matches the **outgoing interface as well as the
address**: the LAN uplink for RFC 1918 and `tailscale0` for `100.64.0.0/10`.
Traffic to another persona or Docker bridge leaves by a different interface and
stays dropped. The existing drops stay in every setting: traffic to the Pi itself
(its LAN and Tailscale addresses, so Haven's published ports, SSH and the admin
console), redirected and invalid connections, and all IPv6. Only replies are
allowed back; nothing on the LAN or tailnet can open a connection to a persona.
If the interface is missing, including `tailscale0` not yet up after a reboot, the
persona gets the Off policy and the launch stops, never a wider rule. A home
network reached through a Tailscale subnet route is not covered by LAN only,
because it leaves by `tailscale0`. Personas keep using public DNS, which LAN only
and Tailscale only block, so the first version uses IP addresses.

**Accepted risk (owner, 2026-12-22):** a compromised app in a LAN-only or
Tailscale-only persona can reach every device on that network that the Pi may
reach. Those devices' own firewalls and tailnet rules are the only limit, and a
tailnet rule sees the Pi, not the persona. This changes no other decision here.

### Companion WebUI ingress decision — #297

The owner approved a Haven firewall exception scoped to the existing Caddy
instance and each explicitly configured companion HTTP endpoint. Companions
publish no host ports. Caddy stays outside persona bridges, and the exception
permits only the configured connection and its established replies. Peer
persona, direct backend and host management access remain denied. Same-persona
communication and the persona's outbound internet setting retain their existing
behavior.

Caddy must enforce Haven owner authentication at each companion HTTPS hostname
before proxying. Remove `haven_auth` from upstream requests and prevent the
app from setting it in downstream responses. Preserve app-specific cookies
where required and strip infrastructure credentials and unnecessary
authorization headers.

Caddy uses a dedicated source bridge that only Caddy joins. The IPv4
firewall permits TCP from Caddy's bridge and address to each reserved route
address on that persona's bridge, only on that route's declared port. The
reverse rule matches only established replies. Addresses derive from the
persona's non-reused UID and sit outside Docker's dynamic allocation range. The
operator adds an explicit route under the authenticated HTTPS wildcard site.
See the [operator procedure](../../../deploy/README.md#persona-app-https-access).

### Generic app routes decision — #337

On 2026-12-15 the owner approved generalizing the FileBrowser route to any
reviewed persona app that declares one WebUI port in `persona-apps/<app>/route`.
The firewall exception above now covers each declared route and port. A
generic `persona_app` Caddy snippet in `status/Caddyfile.tmpl` applies the same
login and header handling as `persona_files`. To leave room for more apps, each
persona with a route reserves a `/28` from `10.231.64.0/18` instead of the
former `/29` from `10.231.0.0/19`, with six route slots. FileBrowser moves to
its new address once on upgrade, and the operator replaces its route line.
There is still no universal frontend, no Haven session inside apps and no
peer-persona reachability.

### Hermes WebUI route decision — #351

On 2026-12-16 the owner approved a browser route for each persona's Hermes
WebUI (`host=hermes slot=4 port=8501`) through the generic route above. Only
the WebUI port is routed. The Hermes gateway API port stays unreachable. The
Hermes WebUI has no login of its own. For now, one Haven login gives access to
every persona's apps. The owner accepted the resulting risk: the Haven cookie
is shared across `*.<TLS_DOMAIN>` with `SameSite=Lax`, so a page served by one
persona's app can send same-site requests that reach another persona's Hermes
WebUI.

#### Same-origin guard replaces the accepted risk — #412, #413

On 2026-12-19 the owner decided (#413) to keep one Haven login for all
personas and to control the cross-persona browser risk with a same-origin
guard, which replaces the risk accepted above once it is deployed. Separate
per-persona logins or passwords are deferred to #424 (parked).

The guard is the `same_origin_guard` snippet in `status/Caddyfile.tmpl`. It
runs on every `<persona>-<app>` host (before the Haven login gate, and again
inside `persona_app`) and on the shared `hermes.<TLS_DOMAIN>` site. It
refuses with 403 any request whose method is not GET, HEAD or OPTIONS, and any
request carrying an `Upgrade` header (Hermes WebUI live streams use
WebSocket), unless `Sec-Fetch-Site` is exactly `same-origin`. When
`Sec-Fetch-Site` is absent it requires `Origin` to equal `https://` plus the
request's own `Host` exactly, and it refuses when both are absent. A refused
request reaches neither the auth service nor the app. The admin console keeps
its own handling and is outside the guard. Offline Caddy fixtures
(`scripts/test-same-origin-guard.sh`) cover cross-site, same-origin, Origin
fallback, case and suffix variants, and WebSocket upgrades.

Residual risk, not removed by this guard: it stops a browser from being used
as a confused deputy across persona subdomains. It does not stop a request
that is genuinely same-origin (script injected into a persona's own origin),
side effects behind a plain GET, or a non-browser client that forges the
headers and already holds a valid Haven session. A peer persona's code that
runs on the host and uses the owner's cookie directly is the persona
isolation boundary above, not this guard. One Haven login still opens every
persona's apps for a signed-in owner.

FileBrowser Quantum v2.1.0-stable is the selected replacement. The pinned
image index includes Linux ARM64. The optional `PERSONA_APPS=hermes,files`
declaration shares the persona's `projects` directory with both apps.
Quantum keeps its database and cache in the separately provisioned `files`
directory, runs with the reserved persona UID/GID, and publishes no ports.
[Published image](https://github.com/gtsteffaniak/filebrowser/pkgs/container/filebrowser/1630175613?tag=2.1.0-stable)

## Amendment 2026-12-21 — mapped UIDs under `userns-remap` (#531)

The owner chose Docker `userns-remap` ([ADR-0013](0013-rootless-container-runtime.md),
option B) and accepted one daemon-wide mapped range. The text above is kept as
written. It is read as follows now that ADR-0013 is implemented and Jarvis was
cut over to `userns-remap` on 2026-12-22 ([#534](https://github.com/jimbobsyouruncle/haven/issues/534)).
*History: this paragraph first said "nothing here is implemented or verified yet"
and that the host UID/GID wording applied until the cutover.* On a host that has
not been moved (rootful Docker), the host UID/GID wording above still applies.

- **"Distinct, non-reused host UID/GID"** means a distinct, non-reused **mapped**
  UID/GID inside the daemon's single subordinate range. The persona's reserved
  UID/GID (100..999, `scripts/provision-persona.sh`) is its container ID, which
  runs on the host as `<base>+uid`. Distinct and never reassigned still hold.
  The account `haven-<persona>` and its reservation remain the record of the
  ID but no longer own the files.
- **Persona data children** (`<p>_data/<app>`) are owned by the mapped
  UID/GID. The `<p>_data` parent stays `0:0:700`.
- **Accepted cost.** There is one range for the whole daemon, not one host user
  per persona. Isolation between personas is slightly less than with separate
  host user IDs: it rests on distinct mapped IDs, modes and the unchanged
  `0:0:700` parent, and a daemon-level compromise still reaches every persona.
  The owner accepted this on 2026-12-21.
- Route addresses derived from the persona UID (above) are expected to keep
  using the reserved ID, which ADR-0013 leaves unchanged; stage 2 audits this.

## Agent Canvas as a persona app decision (2026-12-23, #564, epic #562)

The owner asked that Agent Canvas become one more reviewed entry in
`persona-apps/`, so any persona can enable it and `developer` is only the first.
The owner decided:

1. **Just another app.** `persona-apps/canvas/` follows the general app contract.
   Where the contract had a gap it was extended for every app, with no
   Canvas-only path in the launcher, console, firewall or backup. The route is
   `https://<persona>-canvas.<TLS_DOMAIN>`. The app name `canvas` is separate from
   the reserved persona name `canvas`, which still names the standalone service
   (`haven-canvas`, `canvas_data`), and that service is unchanged.
2. **Sign-in is the Haven login at the edge, and Canvas keeps its own one-time
   key prompt.** (The prompt is gone since the [2027-01-01 amendment](#amendment-2027-01-01--canvas-opens-without-a-key-prompt).) Without the Haven login, Caddy refuses the page, API and
   WebSocket. With it, Canvas shows only its own key prompt, once, on first use.
   Haven neither generates, holds nor injects an Agent Server key. The earlier
   wish that the browser never be asked for a key was dropped. The Canvas UI
   prompts for the key unless it listens on loopback, and the key is sent from the
   browser in the first WebSocket frame, so a proxy cannot supply it. The
   alternatives were refused: a keyless server relies on an upstream bug (a dummy
   `LOCAL_BACKEND_API_KEY` skips key export, and upstream is fixing it), and a
   front proxy would rewrite WebSocket frames and hold the key. The owner accepts
   the prompt. The key stays in the persona's own `canvas/` directory, inside the
   encrypted persona storage and the generic persona backup.
3. **Network follows the persona setting exactly.** Canvas has no firewall rules of
   its own and no assumption that a model provider is on the public internet.
   Internet on allows any public IPv4 port, where the standalone Canvas allowed
   only HTTPS and DNS. Internet off blocks it.

Consequences:

- **Settings-encryption key.** Provisioning generates one per persona when
  `canvas/` is new and empty, as a root-only record in `.secrets/`, with a derived
  persona-owned read-only file the container reads at start (the FileBrowser #428
  pattern). A reconcile never regenerates it, nothing prints it, and losing it
  makes stored provider credentials unreadable. The generic persona backup
  captures `.secrets` and `canvas/`.
- **Same trust domain.** Other apps of the same persona (for example Hermes) share
  Canvas's network, identity and `projects` folder, and can reach its ports. They
  are in the same trust domain. Another persona cannot reach this Canvas: the
  persona firewall admits only Haven's proxy, and only to the route port.
- **IPv6.** The standalone service sets IPv6 sysctls. A persona app does not need
  them: persona networks are created with `--ipv6=false` and the firewall refuses a
  network that has IPv6 (`scripts/persona-firewall.py`).
- **Mounts.** One private directory is mounted at both `/persona` and
  `/home/openhands/.openhands`, because the bundled client requests default
  workspaces under the second path. Checkouts live in the shared `projects` folder.
- **Review.** This is an ADR and authentication change, so the owner merges it.
  Canvas stays optional per persona, and the standalone service remains until #566.

## Amendment 2027-01-01 — Canvas opens without a key prompt

The owner decided that the Haven login is enough for Agent Canvas, with no key to type. This replaces the prompt in
decision 2 above and in the 2026-12-26 amendment below. Approved when the owner merges this text.

- **How.** The pinned Canvas (1.42.0) has a setting, `AGENT_CANVAS_ALLOW_LAN_SESSION_KEY=true`, that puts its server key in the page it
  serves. Decision 2 said this needs loopback, a proxy or an upstream bug; that was wrong. The key stays on, Canvas still generates
  it, and Haven still does not hold or inject it. The page is served with `Cache-Control: no-store`.
- **What still protects Canvas.** Its maker advises the setting only where the network cannot reach the page. Here the port is not
  published, Caddy asks for the Haven login before the page, API and WebSocket, and the persona firewall admits only Caddy.
- **What the owner accepts.** Any other app of the same persona can load the page, so it can read the key. An agent in the persona's Hermes
  could then read Canvas's conversations, use its stored credentials and run commands in Canvas. Those apps already count as one trust domain (below).
  Work that must be kept from a persona's Hermes belongs in another persona.
- **Undo.** Remove the setting and restart Canvas. The prompt returns with the same key.

## Amendment 2026-12-26 — Haven uses Canvas's server key in place (#600)

This narrows decision 2 above. Haven still does not generate, store, supply or inject an Agent Server key, and
the one-time prompt stays. The one change: Haven's root-only secret tool runs a fixed program inside the
persona's own Canvas container, as the persona's user, that reads the key from Canvas's file and uses it for one
local request. That is how Haven replaces the persona's OpenRouter key
([ADR-0014](0014-secret-manager.md#agent-canvas-keys)). The server key does not leave the container and is never
printed, logged, stored or put in an argument. Network isolation, mounts and the browser route are unchanged.

## Amendment 2026-12-25 — Canvas runs only as a persona app (#566)

The standalone Canvas, its supervisor, its two networks and its firewall policy
are removed. This supersedes the statements above and elsewhere that the
standalone service is unchanged or remains. A deploy removes the installed unit,
container, networks and `haven-canvas` rules; persona rules are not changed.
`canvas_data` and its settings key are retained and backed up until the owner
deletes them, and older snapshots stay restorable. The persona name `canvas` and
its UID/GID stay reserved.

## Amendment 2026-12-24 — Hermes capabilities (#602, epic #601)

A capability is a local MCP server that a Hermes image can carry. The catalog is
[`hermes/capabilities/`](../../../hermes/capabilities/README.md): one pinned package per entry, a lock file
with hashes, and a fixed command. A new entry or a new pin is third-party code in the image, so the
owner reviews and merges it.

A selected capability is installed at build time in its own root-owned environment, and the image
declares it in the managed Hermes layer, so every profile sees it and none can change its command.
Nothing is downloaded at start. An image with no selection is unchanged.

A capability runs as the persona's own user, inside the persona's Hermes container. It can read the
persona's files and uses the persona's network setting; it is not a further isolation boundary. Hermes
starts it without the environment's API keys. The `pre_tool_call` secret guard covers its tool calls as
it does any other tool.

## Implementation status (2026-12-22, #556)

Facts only; no decision above changes. Evidence links are the issues and merged
PRs named in each row. "Verified" means observed by the named evidence, not that
the ADR's whole verification list was run.

| Stage | What is true |
| --- | --- |
| Implemented (source, merged) | Epic [#294](https://github.com/jimbobsyouruncle/haven/issues/294) closed 2026-12-18: persona declarations, provisioning and UID/GID reservation (#295), a Hermes per persona (#296), per-persona bridge and firewall (`scripts/persona-firewall.py`), authenticated routes (#297, #337, #351) with the same-origin guard (#412, #413), and declared persona app data in backups (#298). The owner console and root agent of ADR-0009 sit on top ([#345](https://github.com/jimbobsyouruncle/haven/issues/345)). |
| Deployed | On Jarvis. Epic #345's owner acceptance (2026-12-21) created personas from the console, opened their apps, switched personas, restarted and disabled apps and re-enabled a persona with data intact. `doctor.sh` on 2026-12-22 reported 99 passed, 0 warnings, 0 failures, including "Persona assistant identity and storage verified" and "Persona assistant apps running: hermes" ([#555](https://github.com/jimbobsyouruncle/haven/issues/555) closing comment). |
| Verified | ARM64 CI covered same-persona traffic, persistence across recreation and shared files for the first companion app (PRs #302 and #303, recorded on #294, 2026-11-27 and 2026-11-30). On Jarvis's own kernel, in an isolated second Docker daemon with `userns-remap`, rehearsal rows R3 (persona to persona blocked, host gateway blocked) and R5 (the other persona's child directory unreadable, `0:0:700` parent unchanged) passed in two runs on 2026-12-22 ([#535](https://github.com/jimbobsyouruncle/haven/issues/535); [ADR-0013 rehearsal results](0013-rootless-container-runtime.md#rehearsal-results-stage-1-535)). |
| Mapped UIDs | In force on Jarvis since the cutover on 2026-12-22 (#534; amendment above). |
| Unproven | A peer-persona denial test on the live production daemon, as this ADR's verification list asks, is not recorded in the evidence reviewed. #299 (the owner's multi-app acceptance) was superseded by #354 and closed 2026-12-18, so no separate synthetic-peer run is recorded either. Persona-aware login, OIDC, Matrix and multi-human separation are not implemented (postponed above). Restricted-content RunPod routing is not enforced ([ADR-0001](0001-project-scoped-coder.md)). |
