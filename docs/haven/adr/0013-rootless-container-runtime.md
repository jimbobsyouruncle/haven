# ADR-0013 — Rootless container runtime: options and feasibility

**Status: Approved by the owner: option B (`userns-remap`). Implemented, and the
default for new installs (#554, 2026-12-22). Jarvis was moved by the owner-run
cutover (#534, 2026-12-22). A fresh install on a new host and a full recovery
have not been run end to end.** The evidence is in
[Implementation status (2026-12-22)](#implementation-status-2026-12-22-556).
The owner chose B on 2026-12-21 (see
[Owner decision 2026-12-21](#owner-decision-2026-12-21)) and decided the
remaining questions the same day (see
[Owner decisions 2026-12-21 (remaining questions)](#owner-decisions-2026-12-21-remaining-questions)). The options analysis
below is kept as the record of how the choice was made; the ranking in
[Recommendation (ranked)](#recommendation-ranked) is history, superseded by that
decision. *History: as first written (2026-12-21), this document changed no code,
`install.sh`, Compose file, deploy unit or host path, and said that nothing in it
was implemented, deployed or runtime-verified. Where a section below still says
so, it is the 2026-12-21 record; the status section at the end gives the current
facts.* Nothing was run on a Pi 5 or against any container runtime for that first
version:
every verdict and every B-plan claim comes from reading the source named beside
it, plus general knowledge of Docker, and is a prediction to be tested by the
[second-daemon rehearsal](#second-daemon-rehearsal), not evidence. Claims that
could not be grounded in source are listed as
[open questions](#open-questions-not-verifiable-from-source).
**Issue:** [#522](https://github.com/jimbobsyouruncle/haven/issues/522)
(owner request 2026-12-21); decision recorded by
[#529](https://github.com/jimbobsyouruncle/haven/issues/529).
**Related:** HAVEN-INF-008 in the [decision register](../DECISIONS.md) (target:
rootless workers, PoC pending), [ADR-0008](0008-persona-runtime-isolation.md),
[ADR-0009](0009-web-admin-console.md),
[ADR-0011](0011-persona-encryption-at-rest.md),
[ADR-0006](0006-installation-root.md) and the
[migration gates](../MIGRATION.md) ("validate isolation, networking, Caddy
reachability, volumes and recovery on ARM64 before replacing the existing
runtime. Preserve the existing deployment until its replacement is verified").

## Owner decision 2026-12-21

1. **Option B, Docker `userns-remap`, is chosen** in place of A. Reason: there is
   no spare Pi 5 for the scratch-Pi gate that option A needs. The ranking below
   (A gated, then D, then B, then C) is kept as history and is superseded.
2. **Accepted residual risk.** Under B the Docker daemon and its socket stay
   root. A leaked or abused `/var/run/docker.sock` is still root on the host,
   exactly as today (ADR-0009 already records the status container's read-only
   mount as root-equivalent). The gain is narrower: a container breakout lands
   as an unprivileged mapped host UID, not host root.
3. **Test approach.** A **second, isolated `dockerd` on Jarvis** (its own
   data-root, socket, bridge and subnet, `userns-remap` on) runs one throwaway
   persona stack for rehearsal. The production daemon is not touched during
   rehearsal. Cutover of the production daemon is a later, separate stage with
   its own owner approval and rollback (rootful config kept, re-ownership
   reversible).
4. **Remaining decisions** were made later the same day and are recorded in
   [Owner decisions 2026-12-21 (remaining questions)](#owner-decisions-2026-12-21-remaining-questions).
   HAVEN-INF-008 is unchanged.

## Owner decisions 2026-12-21 (remaining questions)

Recorded from the owner's comment on
[#529](https://github.com/jimbobsyouruncle/haven/issues/529); PR #530, which
carries this ADR, was merged (decision 1). The decisions below replace the
former "Owner decisions needed" list. They record choices (*history: first
written as "nothing here is implemented, deployed or runtime-verified"; see the
status section*).

- **Decision 2, ADR-0008/ADR-0011 wording.** Accept one daemon-wide mapped range:
  "distinct host UID" means a distinct **mapped** UID inside it. Accepted cost:
  slightly less isolation between personas than separate host user IDs, because
  all personas' container IDs are offsets in one subordinate range owned by one
  remap user, and the host account `haven-<persona>` no longer owns the files.
  ADR-0008 and ADR-0011 are amended by dated sections in
  [#531](https://github.com/jimbobsyouruncle/haven/issues/531) so the records do
  not contradict this ADR. This ADR governs where they differ.
- **Decision 3, directory modes.** Accepted. Persona child directories may be
  owned by the mapped UID/GID. The `0:0:700` parents (`<p>_data`, key store,
  archives, ledger) stay unchanged. This still rests on rehearsal criterion R5.
- **Decision 4, status container.** The owner's order of preference is: drop the
  status container's Docker-backed tiles if the console already shows that data
  (least new attack surface); else a read-only proxy; an explicit userns
  exception is the weakest. **Verified against source: the console does not
  already show that data independently, so the first option's condition is not
  met and the read-only proxy applies**, subject to stage 2 design and
  rehearsal criterion R11.
  - The console's Status page only renders the status service's own JSON:
    `GET http://status:8088/status/full` (`admin/web/README.md` "Status
    (#440)", ADR-0009 "Status page data source"); it has no Docker socket and no
    other source for it.
  - The Docker-backed data is produced inside the status container:
    `probe_containers()` (`status/app.py:253`, the `WATCHED` list at
    `status/app.py:135`: ollama, open-webui, hermes-agent, haven-status,
    haven-proxy) and `container_logs()` (`status/app.py:224`, used at
    `status/app.py:733`), both through `docker_get()` (`status/app.py:193`). The
    console shows those as the `containers`/`logs` parts of `/status/full`, so
    dropping the tiles from the status container would remove them from the
    console too.
  - The only container state the console gets another way is per-persona app
    state from the host agent (`admin/agent/haven_admin_agent.py:756-767`,
    `docker ps` filtered to `haven-persona-<p>`). It does not cover the stack
    containers above.
  - Dropping those tiles therefore needs a separate owner decision to lose that
    information. It is not decided here.
- **Decision 5, rehearsal daemon firewall.** The second daemon is kept as
  isolated as the live one, with its own firewall rules, so the rehearsal tests
  the real setup. Accepted cost: more setup work. This replaces the open choice
  between `--iptables=false`, a separate network namespace and similar options
  in the [second-daemon rehearsal](#second-daemon-rehearsal).
- **Decision 6, backup compatibility.** Accepted: restoring pre-migration
  snapshots needs the mapping step. The restore rehearsal (R9) is **required
  before cutover**; it pairs with the restore test in
  [#523](https://github.com/jimbobsyouruncle/haven/issues/523).
- **Decision 7, stages.** The stages are filed in order:
  [#535](https://github.com/jimbobsyouruncle/haven/issues/535) (stage 1),
  [#532](https://github.com/jimbobsyouruncle/haven/issues/532) (stage 2),
  [#533](https://github.com/jimbobsyouruncle/haven/issues/533) (stage 3) and
  [#534](https://github.com/jimbobsyouruncle/haven/issues/534) (stage 4).
  **Stage 4, the Jarvis cutover, still needs its own separate owner approval.**

## Context

Docker on Jarvis (Raspberry Pi 5, ARM64, 16K-page kernel, Debian/Raspberry Pi
OS, Docker installed from `get.docker.com` by `install.sh`) runs as root. A
container escape, or anything that can talk to `/var/run/docker.sock`, lands
as root on the host. ADR-0008 gives each persona its own UID/GID, bridge,
firewall rules and private storage, and ADR-0011 encrypts that storage, but the
daemon that starts every container is still root, and every control above is
enforced *by that root daemon's host-side state*.

What already limits the exposure today (so the gain is measured against it,
not against an unhardened Docker):

- Persona containers run as the persona's UID with `cap_drop: ALL` and
  `no-new-privileges` (`persona-apps/*/compose.yml`); `haven-admin` and the
  status container are read-only, capability-free and non-root
  (`admin/docker-compose.admin.yml`, `docker-compose.yml`).
- No persona or agent container mounts the Docker socket. The status
  container mounts it read-only and issues only GET requests
  (`docker-compose.yml`, `status/app.py`); ADR-0009 records that this still
  amounts to root-equivalent read access.
- The admin agent and scripts run as root on the host and call `docker`
  directly (list below).

The residual risk a rootless runtime would remove is: a daemon, `runc` or
kernel-boundary escape from a container becomes an unprivileged host user
instead of root, and a leaked socket gives that user, not root.

### What depends on the runtime today

| Dependency | Source |
| --- | --- |
| Hard-coded socket `unix:///var/run/docker.sock` in seven scripts | `scripts/persona-firewall.py:20`, `scripts/persona-hermes.sh:14`, `scripts/persona-routes.sh:32`, `scripts/persona-archive.sh:70`, `scripts/persona-delete.sh:75`, `scripts/persona-encrypt.sh:253`, `admin/agent/haven_admin_agent.py:149` |
| Bare `docker` / `docker compose` as root | `backup/backup-containers.sh` (pause, unpause, exec, inspect), `scripts/canvas-runtime.sh`, `install.sh` (compose up, network create) |
| Socket mount into a container | `status` (`docker-compose.yml:297`), group set from `DOCKER_GID` (`install.sh:566`) |
| Host `iptables`/`ip6tables` rules on named Docker bridges, in `raw`, `mangle` and `filter` | `scripts/persona-firewall.py`, `scripts/canvas-firewall.py`, `scripts/sandbox-firewall.sh` (`DOCKER-USER`), units `deploy/haven-firewall.service`, `deploy/haven-persona-start.service` |
| Pinned bridge names and fixed addresses | `haven-canvas-eg` (`install.sh:2062`), `haven-files-in` and `10.231.32.2` (`scripts/persona-firewall.py:21-22`), persona routes in `10.231.64.0/18`, `haven-admin` network `172.28.250.0` with Caddy `.2` and console `.3` (`admin/docker-compose.admin.yml`) |
| Caddy publishing 80 (and 443, 443/udp in the TLS render) | `docker-compose.yml:~397`, `docker-compose.yml.tmpl:422` |
| Client-IP allowlist | `status/Caddyfile.tmpl` (`trusted_only`, `remote_ip` over loopback, RFC 1918, CGNAT and the tailnet range), `forward_auth` to `auth` |
| Host-owned persona bind mounts | `scripts/provision-persona.sh`, `persona-apps/*/compose.yml` (`user: PERSONA_UID:PERSONA_GID`, binds from `${PERSONA_DATA_DIR}`), `$HAVEN_DATA_DIR/<p>_data` as `root:root` `0700` with `<uid>:<gid>` `0700` children |
| Start ordering | `haven-persona-keys.service` → `haven-firewall.service` → `docker.service` → `haven-persona-start.service` (`deploy/`) |
| Resource limits | `mem_limit`, `cpus` on ollama, open-webui, status, proxy, haven-admin; `pids_limit` on haven-admin |

## Options

**A. Docker rootless** (`dockerd-rootless`, RootlessKit, `slirp4netns` or
`pasta`). One daemon owned by a dedicated unprivileged host user
(for example `haven-rt`); containers run in a user namespace mapped onto that
user's subordinate UID range; networking, bridges and `iptables` live in a
network namespace the daemon creates.

**B. Docker with `userns-remap`.** The daemon stays root and on the host
network. Container UID/GID 0..N map to one subordinate range. Container root
(and every container UID) becomes an unprivileged host UID.

**C. Rootless Podman with Compose.** Daemonless; each rootless container is a
child of the invoking user; networking by `netavark` and `pasta` in a rootless
network namespace. Compose runs through `podman compose` or `docker-compose`
against the Podman API socket.

**D. Stay rootful.** Record the accepted risk and add compensating controls.

(An option **A′**, one rootless Docker daemon *per persona user*, would match
ADR-0008's per-persona UID most literally but multiplies daemons, sockets,
firewall namespaces and Pi memory by the number of personas. It is noted for
completeness and **not** pursued in this proposal.)

## Per-component verdicts

Verdicts: **works** (no change expected), **change** (works if the stated
change is made), **blocked** (no known way without giving up a recorded
requirement). All verdicts are source-based predictions awaiting the
scratch-Pi gate.

| Component | A. Docker rootless | B. `userns-remap` | C. Rootless Podman | D. Rootful |
| --- | --- | --- | --- | --- |
| Caddy on 80/443 | change | works | change | works |
| Real client IP for `forward_auth` and allowlist | **change; fail-open if unaddressed** | works | change | works |
| Persona firewalls (`persona-firewall.py`) | change (large) | works | change (large) | works |
| `DOCKER-USER` baseline (`sandbox-firewall.sh`, `haven-firewall.service`) | change (large) | works | change (large) | works |
| Persona UIDs, volumes, `provision-persona.sh` | change (large) | change (large) | change (large) | works |
| fscrypt directories and boot unlock ordering | change | works | change | works |
| Admin agent and persona scripts | change (small) | works | change (medium) | works |
| Backup capture, pause/resume, restore | change | change | change | works |
| Status container and socket | change | works (still root-equivalent) | change | works (accepted) |
| Canvas, Hermes, Open WebUI, Ollama, auth | change (small) | works | change | works |
| Fixed bridge addresses, `admin-net` pins | change | works | change | works |
| Tailscale reachability | change | works | change | works |
| cgroup limits (`mem_limit`, `cpus`, `pids_limit`, `pause`) | change | works | change | works |
| Docker 29.x on ARM64 | supported upstream, **unverified here** | supported, **unverified** | not Docker; Podman version choice | works (current) |

### Caddy on 80/443 and the real client IP

Files: `docker-compose.yml` (`proxy`, `80:80`), `docker-compose.yml.tmpl`
(`443:443`, `443:443/udp`), `status/Caddyfile.tmpl` (`trusted_only`,
`forward_auth`).

- **A.** Binding below 1024 needs `net.ipv4.ip_unprivileged_port_start=80` (a
  host-wide sysctl that lets any local user bind 80 and up) or a capability on
  the RootlessKit binary. The larger problem is the source address. The
  default RootlessKit port driver proxies connections in userspace, so Caddy
  would see the proxy's address instead of the client's. `trusted_only`
  allows `127.0.0.0/8`, `10/8`, `172.16/12`, `192.168/16` and `100.64/10`, so
  **every client, including an untrusted one reaching port 80/443, would
  appear to come from an allowed range**. The allowlist would stop filtering
  and the `forward_auth` login gate would become the only barrier. This is a
  fail-open change and blocks the stage that introduces it unless a driver that
  preserves the source address is verified, or Caddy stays in the host network
  namespace (see below). Whether the installed RootlessKit and Docker offer a
  source-preserving driver is to be established on the scratch Pi, not assumed.
- **B, D.** Unchanged: the source address survives Docker's DNAT.
- **C.** Same userspace-forwarding question as A (`pasta` can preserve the
  address; the Compose layer on top is the unknown).
- **Mitigation if unresolved:** keep a single, minimal, rootful edge for
  Caddy only and everything else rootless. This is a mixed mode that keeps a
  root daemon, so it halves the benefit; it needs its own decision.

### Persona firewalls

Files: `scripts/persona-firewall.py`, `scripts/canvas-firewall.py`,
`scripts/sandbox-firewall.sh`, `deploy/haven-firewall.service`.

The firewall model is host `iptables`/`ip6tables` on named host bridges. It
inspects the Docker network for `bridge.name`, `gateway_mode_ipv4` and ICC,
checks `/sys/class/net/<bridge>/bridge` on the host, and hooks `INPUT`,
`OUTPUT`, `FORWARD` and `raw`/`mangle` chains.

- **A, C.** The bridges, their gateway and Docker's own chains exist only in
  the rootless network namespace, not on the host. Host rules would match
  nothing, and the scripts would report the bridge missing and fail closed.
  The rules would have to be applied inside that namespace (entered by PID or
  through RootlessKit), and `DOCKER-USER` and the `gateway_mode_ipv4` options
  must exist there, which is not guaranteed on every Docker version. Container
  egress becomes a userspace connection made by the daemon user, so **the
  host cannot filter it per persona, because every persona's traffic comes
  from one user.** The only per-persona egress control left is inside the
  namespace. The host-gateway block (containers reaching host services) also
  changes: reaching the host is possible through the userspace stack's
  gateway address unless host loopback is disabled. Every one of these needs
  a negative test (see gate G3).
- **B, D.** Bridges are on the host namespace. Rules are unchanged.

### Persona UIDs, GIDs and volumes

Files: `scripts/provision-persona.sh`, `scripts/lib/persona-reservations.sh`,
`persona-apps/*/compose.yml`, ADR-0008 ("distinct non-reused host UID/GID").

- **A.** A container UID is translated through the daemon user's subordinate
  range, so persona data must be owned by the *mapped* host UID, not by the
  persona's reserved account. Two consequences. First, the persona UID is
  still distinct *per persona* at the filesystem level, but every persona's
  container runs under the **same** daemon user, so a daemon-level compromise
  reaches all personas' data (today it reaches all of them as root, so this is
  an improvement, but a smaller one than per-persona daemons, option A′).
  Second, the daemon user must be able to traverse to the bind source, yet
  `<p>_data` is `root:root` `0700` (ADR-0011, `provision-persona.sh`), so
  either the directory ownership/ACLs change, which weakens the structure
  ADR-0008 and ADR-0011 verify (`0:0:700`), or sources are exposed through a
  narrower mechanism. The ownership checks in `provision-persona.sh --check`,
  `persona-reconcile.sh`, `doctor.sh` and the tests encode the current
  layout, and the persona-routes address derivation uses the UID.
- **B.** The same mapping applies to every container (including the ones
  that run as root today: ollama, open-webui, Caddy), and persona data must be
  re-owned to offset UIDs. The "distinct host UID" requirement still holds
  numerically, but the host account of record (`haven-<persona>`) no longer
  owns the files, and all ownership checks change. The mapping is global, so
  there is no per-persona subordinate range. `userns-remap` also does not
  support some host-sharing options (it is not used by the Compose files).
- **C.** The same as A for one rootless user; `podman unshare`-style
  ownership tooling replaces `chown`.
- **D.** Unchanged.

### fscrypt directories and boot unlock

Files: `scripts/persona-keys.py`, `scripts/persona-unlock-boot.sh`,
`deploy/haven-persona-keys.service`, `deploy/haven-persona-start.service`,
ADR-0011.

- fscrypt v2 keys live in the **filesystem** keyring, so plaintext is visible
  to every process, including a rootless daemon, once a key is present. The
  encryption is orthogonal to the runtime for B, which keeps a root daemon.
- **A, C.** A rootless daemon started by a *user* manager at login or linger
  has no ordering relation to `haven-persona-keys.service`, so containers
  could be started over ciphertext (`ENOKEY` on open). The daemon would have to
  run as a *system* unit with `User=haven-rt`, ordered
  `After=haven-persona-keys.service`, replacing the dependence on
  `docker.service` in `haven-persona-start.service` and `haven-canvas.service`
  (`BindsTo=docker.service`). Mount-path traversal as above applies. Crypto-
  erase on delete is unaffected (key removal is by root).
- **D.** Unchanged.

### Admin agent and persona scripts

Files: listed under "What depends on the runtime today".

- The root host agent (ADR-0009) can connect to any socket, so it can drive a
  rootless daemon by changing its `--host`. That is a seven-file mechanical
  change (one variable instead of seven literals), plus pause/exec calls in
  `backup/backup-containers.sh`. Under **A** and **C** the agent keeps its
  allowlist and `SO_PEERCRED` design; it would become a **root process
  acting on a non-root daemon**, which removes the "root-equivalent socket"
  property. Under **B** and **D** nothing changes.
- ADR-0009's `archive_persona` and `delete_persona` rely on Docker's `local`
  log-driver and container-directory cleanup under the Docker root
  (`/var/lib/docker/containers/<id>`). A rootless daemon keeps its data root
  under the daemon user's home, so the cleanup paths and the "no
  `<docker root>/containers/<id>` remains" check must be re-pointed. This
  matters for crypto-erase claims and needs a negative test.

### Backups and restore

Files: `backup/backup.sh`, `backup/backup-containers.sh`, `backup/restore.sh`,
`backup/README.md`, `backup/system/haven-backup-*.service`.

- Capture reads host paths as root and holds no Docker socket (by design), so
  persona data capture is unaffected. Pause/resume of persona containers and
  Canvas needs the cgroup freezer, which works on cgroup v2 only when the
  controller is delegated to the daemon user.
- **A, B, C.** Backed-up files carry the *mapped* ownership. Restore must
  recreate the same mapping range, or restores yield files the persona cannot
  open. The restic repository holds the plaintext view (ADR-0011), so ownership
  metadata inside existing snapshots is rootful-era IDs: a **migration changes
  how old backups restore**, and restore needs a documented mapping step and a
  rehearsal. ADR-0011 already says a restore creates fresh keys.
- Existing backups and the R2 repository are not touched by this proposal.

### Canvas, Hermes, Open WebUI, Ollama, status, auth

- No service needs `privileged`, host networking or an extra capability
  (`cap_drop: ALL` on the persona and admin services). They should run, with
  image-level changes: images that run as root (ollama, open-webui, Caddy) get
  a mapped, unprivileged "root". Ollama binds `127.0.0.1:11434` and
  open-webui publishes `3000`; both go through the port driver (same
  source-IP caveat; the loopback bind needs checking).
- `status` today needs `DOCKER_GID` to read the root socket. In **A** and
  **C** the socket is owned by the daemon user, so the group mapping and
  `install.sh:566` change; the socket's blast radius drops from "root" to
  "the daemon user".
- Canvas starts from `scripts/canvas-runtime.sh` using a named egress network
  (`haven-canvas-eg`) and its own firewall; same netns relocation as above.
- Ollama and Open WebUI memory and CPU caps (`mem_limit: 8g`, `cpus: 3.5`) need
  cgroup v2 delegation of `memory`, `cpu` and `pids` to the daemon user. If
  `cpu` is not delegated the limits are silently not applied, which on a Pi
  with 8 GB shared between inference and the stack is a functional risk, so a
  check is part of the gate.

### Fixed IPs on `haven-admin` and Tailscale

- `172.28.250.2/.3` pins and `scripts/lib/admin-network.sh` assume a bridge
  the host can inspect and reconcile (`admin_network_reconcile/verify` in
  `install.sh`). These need the same relocation as the firewalls.
- Tailscale runs on the host, not in Compose. Tailnet clients reach Caddy via
  the host's tailnet address; whether the source IP is preserved is the same
  port-driver question as Caddy above.

### Docker 29.x and ARM64

Docker documents rootless mode and `userns-remap` for its current releases and
publishes `docker-ce-rootless-extras` for ARM64. Whether the exact Docker 29.x
build `install.sh` installs, RootlessKit's port driver, and the Pi 5's 16K-page
kernel (user namespaces, cgroup v2 delegation, `nf_tables` inside a user
namespace) all behave on Jarvis's OS image is **not verified**. That is gate G1.

## Comparison and residual risk

| | A. Docker rootless | B. `userns-remap` | C. Rootless Podman | D. Rootful |
| --- | --- | --- | --- | --- |
| Escape lands as | unprivileged daemon user | unprivileged mapped UID (but daemon and socket stay root) | unprivileged user | root |
| Leaked socket gives | daemon user | **root** | daemon user | **root** |
| Effort | High | Medium-high | Highest (Compose, scripts, firewall, `docker` CLI users) | None |
| Breaks ADR-0008 wording | reinterpret "distinct UID" as mapped range | same | same | no |
| Client-IP risk | high until proven | none | medium | none |
| Firewall rewrite | yes | no | yes | no |
| Rollback | keep rootful daemon installed, revert ownership map | revert daemon config, revert ownership map | keep rootful | n/a |
| Residual risk after | cross-persona reach via the one daemon user; host sysctl for low ports; weaker host-level egress control | root daemon and socket; escape is contained only for container UIDs | as A, plus less-tested Compose path | status quo |

## Recommendation (ranked)

*History, superseded by the [owner decision](#owner-decision-2026-12-21): the owner chose B.*

1. **Option A, Docker rootless, as the target, conditional on a scratch-Pi
   gate; stay on D until the gate passes.** It is the only option that removes
   root from both the escape path and the socket, it keeps the Compose files
   and most scripts, and Docker's own tooling is the least change. Its large
   costs are the firewall relocation and the client-IP path. Both are
   testable without touching Jarvis, which is why the first stage is a scratch
   Pi 5. If the client-IP gate cannot be met, **do not adopt A as a full
   replacement**; fall back to rank 2.
2. **Option D, stay rootful, with the risk recorded.** This is the
   no-regression default and the safe fallback. It leaves root-equivalent
   daemon and socket exposure, accepted for as long as the owner accepts it,
   mitigated by the existing controls in the context section.
3. **Option B, `userns-remap`.** It leaves the daemon and socket root, so the
   main residual risk (socket and daemon compromise) stays, and it still
   forces a data re-ownership migration that weakens ADR-0008/ADR-0011
   tooling. Its only real gain over D is that a container breakout is not
   host-root. Reasonable only if A fails its gate and the owner wants an
   intermediate step.
4. **Option C, rootless Podman.** Same isolation benefits as A, with the
   highest rewrite cost (Compose compatibility, label-based scripts such as
   `com.docker.compose.project`, the firewall and every `docker` call). Not
   recommended for a single-owner Pi where the stack is already Docker-shaped.

The ranking is a recommendation, not a decision.

## Option B plan (approved direction; history: written 2026-12-21 before stages 1 to 4 ran)

Everything in this section is source analysis plus Docker's documented
`userns-remap` behavior. It is a plan to be proven by the rehearsal, not a
record of anything that works. Haven today is Docker Compose on a Raspberry Pi 5
(per-persona Compose projects, a root host agent that calls `docker` directly,
fscrypt-encrypted persona data under `$HAVEN_DATA_DIR`).

### What `userns-remap` does here

The daemon, its socket and `iptables` handling stay root and in the host network
namespace. With `"userns-remap": "default"` (or a named user) in
`/etc/docker/daemon.json`, container UID/GID `N` runs as host UID/GID
`<base>+N`, where `<base>` and the range size come from the remap user's
`/etc/subuid` and `/etc/subgid` entries. Container root becomes host UID
`<base>`. The mapping is **one range for the whole daemon**: there is no
per-persona range. Per Docker's documentation (not verified on Jarvis), the
daemon keeps images, containers and volumes for a remapped daemon in a separate
`<data-root>/<base>.<base>/` tree, so the images, containers and anonymous
volumes of the current unmapped daemon are not visible after enabling it.
Haven's stack uses digest-pinned registry images plus locally built ones
(`status`, `haven-admin`, `hermes` via `build:`), so cutover implies re-pull and
rebuild.

### What does not change

- **No client-IP, port-driver or firewall rewrite.** Containers stay on host
  bridges, Docker's DNAT keeps the source address, and the host `iptables`
  state is still the daemon's. `status/Caddyfile.tmpl` (`trusted_only`,
  `forward_auth`), `docker-compose.yml` (`proxy` `80:80`),
  `docker-compose.yml.tmpl` (`443`), `scripts/persona-firewall.py`,
  `scripts/canvas-firewall.py`, `scripts/sandbox-firewall.sh` and
  `deploy/haven-firewall.service` need no change by design. The rehearsal still
  proves it (criteria R3, R4).
- No low-port sysctl (Caddy publishes through the root daemon).
- The seven hard-coded `unix:///var/run/docker.sock` literals and the bare
  `docker`/`docker compose` calls in `backup/backup-containers.sh`,
  `scripts/canvas-runtime.sh` and `install.sh` keep working: the daemon and its
  socket are the same root-owned socket.
- The admin agent's allowlist and the root-host-agent design (ADR-0009) are
  unchanged apart from the peer-UID item below.
- fscrypt keys, key custody and crypto-erase (ADR-0011) are unchanged: key
  handling is root-only on the host and not visible to the runtime.
- Option A's gates G1-G8 are not used. Their relevant parts (pause/unpause,
  restore, ownership, fscrypt ordering) are re-expressed as the rehearsal
  criteria below.

### What changes

**1. Persona and volume ownership (the main migration).**
Persona containers run as `user: PERSONA_UID:PERSONA_GID` with
`PERSONA_UID/GID` chosen in 100..999 by `scripts/provision-persona.sh`
(candidate loop from 999 down to 100). Under remap those container IDs are
host IDs `<base>+uid`. Bind-mounted state must therefore be owned by the mapped
IDs for the containers to write it. Affected, by source:

| Path (source) | Today | Under B |
| --- | --- | --- |
| `$HAVEN_DATA_DIR/<p>_data` (`provision-persona.sh`, `persona-encrypt.sh`) | `0:0:700` | expected unchanged (see 2) |
| `<p>_data/<app>` children (`provision-persona.sh:231,290`) | `<uid>:<gid>:700` | `<base+uid>:<base+gid>:700` |
| `<p>_data` secrets (`files-config.yaml` etc., `provision-persona.sh:223`) | `<uid>:<gid>:400`, `0:0:600` | mapped owner for the container-read ones; root-owned ones unchanged |
| Canvas `canvas_data/persona`, `canvas_data/projects` (`docker-compose.yml.tmpl`, `backup/restore.sh` `CANVAS_IDS`) | `CANVAS_UID:CANVAS_GID` | mapped |
| `ollama_data`, `webui_data`, `caddy` (`docker-compose.yml`) | owned by whatever the root-running images created (root or the image user) | mapped from the image's container UID |
| `status-verifier` socket dir | `HAVEN_UID`-owned | mapped (see 4) |

Re-ownership is a recorded, reversible operation: a **ledger** of
`path, old uid:gid, new uid:gid` written root-only before any `chown`, applied
with a no-dereference, one-filesystem `chown -R` (`--no-dereference`, never
across mount points) while the persona is stopped and its fscrypt key is
loaded, and reversed from the ledger (or by subtracting `<base>`) on rollback.
The host account of record (`haven-<persona>`) keeps its reserved UID/GID in
`/etc/passwd` and the reservations ledger; it no longer owns the files. The
reservation scripts (`scripts/lib/persona-reservations.sh`) are unchanged: the
mapped IDs are derived, not reserved. Open: the `/etc/subuid` range must be
large enough for every container UID in use, including `HAVEN_UID`,
`HAVEN_ADMIN_UID`, `CANVAS_UID` and any ID above 65535 (default range size
65536); the actual values are host-specific and not in the repo.

**2. `0:0:700` parents and the checks that assert them.**
`<p>_data` is `root:root 0700` so no other host user can traverse it. The
container process never traverses that path: the daemon (host root) resolves and
bind-mounts the child source, and the container sees only the mounted
directory. So the expectation is that the `0:0:700` parent, the key store, the
archives directory and the ledger stay exactly as they are, and **ADR-0008 and
ADR-0011's `0:0:700` requirement still holds**. This is the opposite of option
A's traversal problem and is the largest simplification B has over A. It is an
expectation, not a fact: rehearsal criterion R5 proves it. What does change is
the child ownership assertion `<uid>:<gid>:700` (and the `400`/`600` secret
rows), which must accept the mapped IDs. By source, assertions to update in the
later implementation stage:

- `scripts/provision-persona.sh` (`--check`, lines 198-231, 283-310);
- `scripts/persona-reconcile.sh`, `scripts/persona-encrypt.sh`,
  `scripts/persona-archive.sh`, `scripts/persona-delete.sh`,
  `scripts/persona-restore.sh` and `scripts/persona-keys.py` for any child-owner
  comparison (their `0:0:700` parent checks do not change);
- `doctor.sh` persona checks and the tests that encode the layout
  (`scripts/test-doctor-personas.sh`, `scripts/test-persona-*`).

Which of those compare children against the reserved UID rather than only the
parent was not exhaustively traced here; that audit is the first task of
stage 2.

**3. ADR wording.** ADR-0008 says "distinct, non-reused host UID/GID". Under B
the persona's *container* UID maps to a distinct host UID inside one daemon-wide
range, so numerically distinct and never reused still holds and filesystem
isolation between personas is unchanged, but the account named `haven-<p>` is no
longer the file owner. Decision 2 (above) accepts this reading; the clarifying amendments to
ADR-0008 and ADR-0011 are made in #531.

**4. Docker socket and peer-UID items under remap.**
- **Status container** (`docker-compose.yml:297`, `user:
  "${HAVEN_UID}:${DOCKER_GID}"`, `DOCKER_GID` from `install.sh:566`): the
  socket stays `root:docker 0660` on the host. Container GID `DOCKER_GID` maps
  to `<base>+DOCKER_GID`, which is not the host `docker` group, so the status
  container is expected to **lose socket access** and need a different
  arrangement. Per decision 4 the arrangement is a
  host-side read-only proxy of the same GET-only subset, giving status a
  narrower socket than the Docker one (this would reduce the ADR-0009 caveat);
  dropping the tiles needs a separate owner decision and running status in the
  host user namespace is the weakest option. The proxy's design is stage 2 work.
- **Admin console** (`admin/docker-compose.admin.yml`, bind of
  `/run/haven-admin`): the root agent authorizes callers by `SO_PEERCRED` UID
  (`admin/agent/haven_admin_agent.py:1317,1923`, `HAVEN_ADMIN_UID`). A
  connection from the remapped container will present `<base>+HAVEN_ADMIN_UID`,
  so `allowed_uids` and the socket directory ownership (`root:<admin GID>
  0750`) need the mapped IDs. Whether `SO_PEERCRED` reports the mapped host UID
  here is the expectation from how credentials are translated across user
  namespaces; confirm in rehearsal.
- **`persona-delete.sh:169-172`** reads `DockerRootDir` and checks
  `<root>/containers/<id>` is gone to support the crypto-erase claim. With
  remap, container directories live under the remapped sub-root, so the path
  check must be re-pointed (a false pass otherwise); needs a negative test.

**5. Images that run as root.** `ollama`, `open-webui` and `proxy` (Caddy) run
as container root. Under remap that is an unprivileged host UID `<base>` with
full capabilities inside the container's user namespace only. Their data
directories need mapped ownership (item 1). Read-only repo bind mounts
(`./status/Caddyfile`, `./status/app.py`, `./openwebui`) are read as "other" by
mapped IDs and must stay world-readable; this is true today for the repo files
by mode, not verified for every file.

### `userns-remap` incompatibilities

| Feature | Present in Haven source? | Effect |
| --- | --- | --- |
| `privileged: true` | No. `persona-app-check.py` rejects it (`test-persona-app-check.py`), as it does `cap_add`, `devices` and `network_mode: host` | Docker refuses privileged containers with remap unless `userns_mode: host`; none are needed. Keep the rejection. |
| `--userns=host` / `userns_mode: host` | No | Not used. If a service ever needs it (the status socket question), it opts that one container out of the protection and needs the security escalation in AGENTS.md. |
| `network_mode: host` | No in the stack files searched (persona apps reject it) | Incompatible with remap; not needed. Canvas and status use bridge networks. |
| Host path bind mounts | Yes: all persona and stack state, `./status/*`, `./openwebui`, `/run/haven-canvas/firewall-ready`, status's `/data/*` read-only mounts, `/run/haven-admin` | Work, but ownership and mode must suit the mapped IDs (items 1, 4, 5). The `/run/haven-canvas/firewall-ready` marker's mode and the status measured mounts are checked in rehearsal (R6). |
| Docker socket mounts | One: `status` (read-only). None for persona apps (ADR-0008 forbids), none for admin console | See item 4. |
| `pid: host`, `ipc: host`, device mounts, `cap_add` | Not found in the Compose files searched | Not used. |
| Bind-mounted host Unix sockets | `status-verifier` dir, `/run/haven-admin` | Same peer-UID and ownership issues (item 4). |
| `docker pause`/`unpause`, cgroup limits (`mem_limit`, `cpus`, `pids_limit`) | Yes (`backup/backup-containers.sh`, Compose) | Unrelated to userns; the root daemon keeps cgroup control. Verified in rehearsal (R7), not assumed. |
| Fixed addresses and named bridges | Yes (`haven-canvas-eg`, `haven-files-in`, `haven-admin`) | Unchanged on the host namespace; verified in R3. |

### Fscrypt unlock ordering and start units

Unchanged in structure. `haven-persona-keys.service` already runs
`Before=haven-persona-start.service`; `haven-persona-start.service` already
`After=` keys, firewall and `docker.service`; the daemon stays a system unit
that does not touch persona data until `persona-reconcile.sh` starts the
persona projects. Remap does not change when plaintext is visible, since the
key is in the filesystem keyring. Two checks:

- The `chown` migration (item 1) and its reversal must run only with the
  persona's key loaded: on a locked directory names are ciphertext and new
  files cannot be created; a `chown` over locked content would be wrong or fail.
  The migration therefore runs inside the stop-the-persona, key-present window,
  as root, using the existing unlock command.
- Enabling `userns-remap` requires restarting the daemon, which restarts the
  stack and, through `BindsTo=docker.service`, `haven-canvas.service`
  (`deploy/haven-canvas.service`). Order is: stop persona starts, change, then
  start; a drop-in cannot make persona starts race the firewall
  (`haven-firewall.service` is `After=docker.service`).

### Backups and restore mapping

- Capture reads host paths as the unprivileged `haven-backup` account with no
  Docker socket (`backup/system/*.service`, `InaccessiblePaths=-/var/run/docker.sock`)
  and the pause/resume path uses `docker pause` (`backup/backup-containers.sh`),
  both unchanged. Whether the capture account can still **read** persona files
  now owned by `<base>+uid` is a real question: today it reads through a
  mechanism recorded in `backup/README.md` and `scripts/lib/read-probe.sh`,
  which was not traced against a mapped owner here. Open question; rehearsal
  criterion R8 reads a mapped-owner file as the capture account.
- Existing snapshots carry rootful-era owner metadata (the persona UID or `0`).
  After the migration the live files carry `<base>+uid`. A restore into a
  mapped system must apply the same mapping (`rsync --chown`, as
  `backup/restore.sh:257` already does for Canvas via `CANVAS_IDS`) or the
  persona cannot open its files. A restore into an unmapped (rolled-back)
  system must apply the inverse. Snapshots taken during the mapped period must
  be restorable on an unmapped system and vice versa; no snapshot is rewritten.
  Mapping is therefore a **restore-time step**, not a snapshot change, and
  needs the restore rehearsal (R9). Existing backups and the R2 repository are
  not touched. ADR-0011 already says a restore creates fresh keys.

### Second-daemon rehearsal

A second `dockerd` on Jarvis, with the production daemon untouched:

- its own `--data-root` (a new directory on the same flash), `--host
  unix:///run/haven-rehearsal/docker.sock`, `--pidfile`, `--exec-root`;
- its own bridge (`--bridge` or a named network) and non-overlapping
  `--bip`/default address pool, so it cannot collide with the production
  bridges, the `10.231.64.0/18` persona route range, `10.231.32.2` or
  `172.28.250.0` (`scripts/persona-firewall.py:21-22`,
  `admin/docker-compose.admin.yml`);
- its own firewall rules, as isolated as the live daemon's (decision 5), that
  cannot alter production chains. This is the central risk: two daemons both
  programming `DOCKER-USER`, `FORWARD` and NAT chains on one host can conflict,
  and the second daemon's iptables behavior was **not verified**. The mechanism
  that achieves this without touching production chains is stage 1 design work
  and must be recorded with the rehearsal results;
- `--userns-remap` with a dedicated remap user and its own subuid/subgid range
  (not overlapping with any account in `/etc/subuid` or `/etc/passwd`);
- one throwaway persona stack: a synthetic persona (new reservation, own
  fscrypt directory, no real data), the `sample-web` or `files` app from
  `persona-apps/`, plus Caddy and the `haven-admin` console pair for the socket
  checks. No real persona data, no production secrets, no R2 access.

Success criteria (each a sanitized pass/fail line):

- **R1** The second daemon starts with remap on and the production daemon's
  containers, networks and `iptables` rules are unchanged (compare before and
  after).
- **R2** Images pull/build on the rehearsal data-root; a container runs as the
  expected host UID `<base>+uid` (`ps` on the host) and cannot write outside its
  mounts.
- **R3** Bridge and fixed-address pins hold; persona-to-persona and
  host-gateway egress are still blocked by an adapted `persona-firewall.py`
  run against the rehearsal bridge names (negative tests).
- **R4** A request from an address outside `trusted_only` is refused by Caddy
  and a trusted one is seen as itself (source address survives DNAT).
- **R5** The `0:0:700` parent stays and the mapped-owner child is writable by
  the container; a second synthetic persona's mapped child is not readable.
- **R6** All bind mounts used by the stack work (read-only, `create_host_path:
  false`, the firewall-ready marker, the status measured mounts).
- **R7** `pause`/`unpause`, `mem_limit`/`cpus` and `pids_limit` take effect.
- **R8** The capture account reads a mapped-owner file; backup capture
  completes.
- **R9** A restore of that capture into the mapped layout (with the mapping
  step) and into an unmapped layout (inverse) both yield files the persona can
  open.
- **R10** Re-ownership then reversal restores the original `uid:gid` for every
  ledger entry (byte-for-byte listing diff).
- **R11** The status-socket arrangement (item 4) and the admin-agent peer-UID
  check work, and the old arrangement is shown to fail closed.
- **R12** After a locked boot (key absent), starting the throwaway persona
  fails cleanly rather than creating files over ciphertext; after unlock it
  starts. Teardown leaves no rehearsal process, socket, bridge, rule or data.

Exit: all pass, or the owner chooses to stop (stay on D). Rollback: stop and
remove the second daemon and its data-root; the production daemon was never
changed.

### Follow-up stages (four; history: filed 2026-12-21, none started then)

All four are done: #535 and #532 and #533 merged and deployed, and #534 (the
cutover) ran on 2026-12-22. See the status section.

Each stage is one lane, owner-merged, with its own rollback. The rootful
configuration stays installed and runnable throughout.

1. **Rehearsal harness and run (operations, owner-run on Jarvis; [#535](https://github.com/jimbobsyouruncle/haven/issues/535)).** The
   second-daemon recipe above as a script that is idempotent and tears itself
   down, and its sanitized R1-R12 results. *Rollback:* tear down the second
   daemon; nothing else changed.
2. **Runtime-neutral seams on rootful (implementation; [#532](https://github.com/jimbobsyouruncle/haven/issues/532)).** Audit and relax the
   child-owner assertions to accept an optional mapped offset read from one
   source, the status-socket arrangement, the admin-agent mapped-peer
   `allowed_uids`, the `DockerRootDir` re-point in `persona-delete.sh`,
   `doctor.sh` checks of the active mode, and tests. No behavior change on
   rootful. Normal owner-merge deployment. *Rollback:* revert the PR (ADR-0006).
3. **Re-ownership and restore tooling (implementation; [#533](https://github.com/jimbobsyouruncle/haven/issues/533)).** The ledger-based
   `chown` migration and its reversal, and the restore mapping step, each with
   a dry run and a negative test, exercised on the rehearsal stack. *Rollback:*
   revert the PR; no host data changed by merging.
4. **Jarvis cutover (operations, separate owner approval, ADR-0006; [#534](https://github.com/jimbobsyouruncle/haven/issues/534)).** Requires the R9 restore rehearsal first. Verified
   backup first; stop the stack; write `userns-remap` to `daemon.json` keeping
   the rootful file; restart; re-own with the ledger; re-pull and rebuild
   images; start Caddy, then personas; verify R2-R12 live. *Rollback:* stop the
   stack, revert `daemon.json`, restart, reverse ownership from the ledger,
   start the previous images/units; if data is damaged, restore from the
   encrypted backup by owner decision (ADR-0006). The window includes downtime
   and image rebuild.

### Open questions (not verifiable from source)

- Whether the child owner comparisons beyond `provision-persona.sh` assume the
  reserved UID (audit in stage 2).
- Whether bind mount of a `root:root 0700` parent works for the mapped
  container as expected (R5).
- Whether `SO_PEERCRED` shows the mapped UID to the root agent (R11).
- How a second `dockerd` on the same host coexists with the production
  `iptables`/`DOCKER-USER` chains, and which isolation option is safe.
- The subuid/subgid range available on Jarvis and whether it covers every
  `HAVEN_UID`, `HAVEN_ADMIN_UID`, `CANVAS_UID` and persona UID.
- How the `haven-backup` capture account reads files owned by mapped IDs.
- The exact Docker 29.x build's `userns-remap` behavior on the Pi 5 16K-page
  kernel (unverified in this repository).
- Whether Caddy (container root, no `cap_drop`) binds 80/443 as mapped root
  (expected, since Docker publishes through the host daemon).

## Owner decisions still open

None of the former "Owner decisions needed" remains open: all are recorded in
[Owner decisions 2026-12-21 (remaining questions)](#owner-decisions-2026-12-21-remaining-questions).
Still to be decided later, each by the owner (*history: the stage 4 approval
below was given and the cutover ran on 2026-12-22*):

- **Stage 4 cutover approval** ([#534](https://github.com/jimbobsyouruncle/haven/issues/534)),
  after stages 1 to 3 and a passing rehearsal including R9.
- **Dropping the status container's Docker-backed tiles**, only if the owner
  chooses to lose that information (decision 4).

## Stage 2 implementation notes (#532, owner decisions 2026-12-21)

Source only when written; stage 2 was merged and deployed, and the cutover has run since (see the status section).

- **Offset source.** One variable, `HAVEN_USERNS_BASE`, read by
  `scripts/lib/userns-base.sh` (shell) and `validated_userns_base()` in the
  admin agent. Unset, empty or `0` is today's rootful runtime. Otherwise a
  plain decimal 65536 to 4294901759; anything else is refused, never read as 0.
- **Where the offset lives (#544).** The owner creates `/etc/haven/userns-base`
  (root-owned, 0644 or tighter, one decimal line) before the cutover; absent
  means rootful. `install.sh` validates it on every deploy (a symlink, a
  non-root owner, group or other write, or a bad value fails the deploy) and
  renders `HAVEN_USERNS_BASE=` into `/etc/haven/admin-agent.env`. With the
  variable unset, the shell scripts read the file. Owner step on the host, then
  deploy: `echo <base> | sudo tee /etc/haven/userns-base`, `sudo chmod 0644`,
  `sudo chown root:root`. `doctor.sh` fails if the file and the agent env
  disagree. Remove the file and redeploy to roll back.
- **Persona scripts.** `provision-persona.sh` expects child directories owned
  by `(uid + base):(gid + base)`; the `0:0:700` parents are unchanged. With an
  offset the unmapped owner fails closed. `persona-delete.sh` requires the
  Docker data directory to be the `<base>.<gid>` sub-root before it trusts the
  log-directory check.
- **Admin agent.** `allowed_uids` is the exact set `{0, admin_uid, base +
  admin_uid}`, never a range; with no offset it is `{0, admin_uid}`. The admin
  UID and GID must lie in the 65536-ID range, and the socket group becomes
  `base + admin_gid`.
- **Status container.** `status/docker_proxy.py` is the only Docker socket
  client for status (GET allowlist). #532 ran it as a second container; the
  2026-12-22 notes below move it to the host. Residual risk: a filter bug is
  root-equivalent API access.
- `doctor.sh` reports the runtime mode.

## Pre-cutover source fixes (2026-12-22, #534)

Reading the stage 2 code against the cutover steps found paths that worked
rootful but would break, or be undone by the next deploy, under remap. All are
no-ops while the offset is 0, except the first, which applies in both modes.

- **Docker proxy on the host.** A remapped container cannot open the root-owned
  Docker socket, and `userns_mode: host` for one container would give up the
  protection this ADR adds. `haven-docker-proxy.service` runs the same filter as
  root with an empty capability set, no network and one writable directory. Its
  socket directory is root-owned and setgid to the status container's group as
  the host sees it. The trade-off: a process outside any container now holds the
  socket, where a filter bug was already root-equivalent.
- **DNS-01 token.** Caddy's mapped root cannot read the root-owned 0600 token.
  `install.sh` keeps a 0400 copy owned by the offset in a root-only directory and
  mounts that. The original stays the file the owner edits; the copy is removed
  when the offset is 0. The secret therefore exists twice on the host.
- **Deploy.** `install.sh` applies mapped owners to `status-verifier`, the
  admin-agent socket directory and the backup log's group, and the Canvas,
  Hermes and Caddyfile preflights expect mapped owners instead of refusing.
- **Persona routes.** `persona-routes.sh` accepts and writes route files owned by
  Caddy's mapped root.
- **Backup and restore.** Capture accepts mapped Canvas and persona owners, and
  manifests keep plain IDs. Restore writes the owners of the host it runs on. An
  invalid offset marks the backup incomplete and stops a restore.

Checked on a remapped Docker 29.9.3 (amd64, not Jarvis): the status app through
the host proxy, the admin console through the agent, and the token copy. Not
checked under remap: Canvas, Hermes, Caddy with the token, a full `install.sh`,
and real `backup.sh` / `restore.sh` runs. The proxy unit has not yet run under
systemd.

## Rehearsal results (stage 1, #535)

Run by the owner on 2026-12-22 (UTC), from 2112c1d5c3c47333a859ea0f125f1549d7e3e315, harness hash as printed
below. Mechanism: second `dockerd` in its own network namespace (see
docs/haven/rehearsal-userns.md); the production daemon and chains were only
read.

Two runs are combined here, because Caddy was not in the first run's image tar.
Rows are as printed; only terminal line wrapping was repaired. Each run on its
own ended `Overall: INCOMPLETE` because of the images it did not carry.

Run A:

- Run (UTC): 2026-12-22T02:57Z; harness sha256 abb43f3d099b
- Isolation: dockerd in its own network namespace, rules private to it
- Docker: 29.10.1; kernel 6.18.60+rpt-rpi-2712; arch aarch64
- Remap: user haven-rehearsal, one daemon-wide range of 65536 IDs; storage driver overlay2
- Real images: from an owner-supplied tar, no network; data directories made base:base by the harness (stand-in for #543)

| ID | Result | Evidence |
| --- | --- | --- |
| R1 | PASS | own namespace, remap on; production iptables v4/v6, host links, containers and networks identical before, after start, at the end and after teardown |
| R2 | PASS | container uid 998 runs as host uid base+998; write outside its mounts refused; writable mount is writable; image built on the rehearsal data-root by import (no registry pull) |
| R3 | PASS | named bridge present; fixed address pin holds; persona chains are in the namespace; same-persona control reachable; second persona server up; second persona control reachable; persona-to-persona blocked; host listener up (control); host-gateway blocked |
| R4 | PASS | source address survives DNAT for a trusted and an untrusted client; trusted_only ranges of Caddyfile.tmpl admit the trusted source and refuse the other; Caddy itself not run (no egress to pull it): this is the DNAT and range model, not the Caddy binary |
| R5 | PASS | 0:0:700 parents hold; mapped child writable by its persona; other personas child not readable; parent unchanged after use |
| R6 | PASS | repo file readable read-only as a mapped uid; read-only bind enforced; 0444 firewall-ready style marker readable; measured read-only mount works; missing bind source refused, not created |
| R7 | PASS | pause accepted; pause freezes the workload; unpause accepted; unpause resumes it; memory limit effective; pids limit effective; cpu limit effective |
| R8 | PASS | fixture is owned by a mapped id; capture-style account reads a mapped-owner file; same account without the capability is refused (control); read-probe walk of the persona tree finds nothing unreadable; production backup.sh not run (it writes production state and R2) |
| R9 | PASS | mapped restore opens as the persona in a container; inverse mapping reproduces the original listing (owner, mode, type); unmapped restore is owned by the plain persona uid and its mode admits the owner; capture is tar, not backup/restore.sh (that touches production state and R2) |
| R10 | PASS | re-ownership applied to 4 ledger entries, symlink itself included; reversal listing identical to the original |
| R11 | PASS | old docker-group arrangement fails closed under remap; control: the same probe succeeds when the socket is world-readable; SO_PEERCRED shows the mapped host uid to a root listener; read-only status proxy not built yet (stage 2, 532) |
| R12 | PASS | locked start refused by the guard; an unguarded start also fails closed (no plaintext over ciphertext); no files created while locked; starts after unlock; teardown left no process, socket, namespace, cgroup, account or data |
| IMG-caddy | SKIP | image not in the supplied tar |
| IMG-ollama | PASS | control: container root is refused in a root-owned directory; started and healthy by its own healthcheck; container root is host uid 1048576; the service itself created 6 entries; wrote its data directory as host uid 1048576 |
| IMG-open-webui | PASS | control: container root is refused in a root-owned directory; started and healthy by its own healthcheck; container root is host uid 1048576; the service itself created 11 entries; wrote its data directory as host uid 1048576 |

Run B (`haven-caddy:2.11.9-dns`, the image the TLS-rendered Compose pins for
the proxy, and the status image):

- Run (UTC): 2026-12-22T03:14Z; harness sha256 abb43f3d099b
- Isolation: dockerd in its own network namespace, rules private to it
- Docker: 29.10.1; kernel 6.18.60+rpt-rpi-2712; arch aarch64
- Remap: user haven-rehearsal, one daemon-wide range of 65536 IDs; storage driver overlay2
- Real images: from an owner-supplied tar, no network; data directories made base:base by the harness (stand-in for #543)

R1 to R12 PASS again, including R11.

| ID | Result | Evidence |
| --- | --- | --- |
| IMG-caddy | PASS | control: container root is refused in a root-owned directory; started and healthy by its own healthcheck; container root is host uid 1048576; the service itself created 4 entries; wrote its data directory as host uid 1048576 |

Owner notes: the data directory for the harness was the default
`/var/lib/haven-rehearsal`; R11 peer credentials were run. Not covered: Canvas,
Hermes, the status application and the Docker proxy were not started in it,
and `backup.sh` / `restore.sh` were not run (see R8, R9).

Decision: all rows PASS across the two runs. Stage 4 still needs its own
separate approval.

## New installs (#554)

Owner request 2026-12-22, after the cutover in #534: the remap is the permissions
model, so a new install gets it by default. Source and offline tests only; **a
real fresh install on a new host (or a throwaway VM) has not been run.**

- **One implementation.** `scripts/lib/userns-setup.sh` holds the account
  (`haven-remap`), the subordinate id range (`196608`, 65536 ids), the
  `daemon.json` key and the `/etc/haven/userns-base` write. `install.sh`,
  `scripts/userns-init.sh` and `scripts/userns-cutover.sh` all call it.
- **New hosts only.** `install.sh` turns the remap on, restarts Docker and only
  then goes on to pull images, when the host has no Haven data (the data
  directory is absent or empty) and no Docker containers, images or volumes, and
  it is run as root. If it is not root, it warns and leaves Docker rootful.
- **Existing hosts are never changed.** Any Haven data or Docker content leaves
  the runtime as it is; the installer prints the pointer to
  `scripts/userns-cutover.sh`, whose backup and restore-test gate is unchanged.
  Re-running on a remapped host does nothing.
- **Stops, with the reason:** an overlapping subordinate range, an account that
  already uses an id in the range, another range for `haven-remap`, or a
  `daemon.json` that is unreadable, not a JSON object, or already sets
  `userns-remap`. If Docker does not start with the remap, the previous
  `daemon.json` is put back and the install stops.
- **Data folders.** A directory the installer creates (`caddy`, `ollama_data`,
  `webui_data`, `hermes_data`) gets its mapped owner. One that exists is never
  re-owned, except an empty one on a host that this same run just made remapped
  (`scripts/bootstrap.sh` pre-creates an empty `hermes_data`).
- **Restore onto a new host.** `restore.sh` writes mapped owners only when
  `/etc/haven/userns-base` exists, so on a new host the guide runs
  `sudo bash scripts/userns-init.sh` first (the same new-host step) and restores
  as root afterwards ([backup README](../../../backup/README.md)).
- **`doctor.sh`** warns, no longer only informs, when Haven runs rootful.
- **Accepted risk, unchanged:** the daemon and socket stay root (decision 2).
  The new surface is privileged host setup (an account, `/etc/subuid`,
  `/etc/subgid`, `/etc/docker/daemon.json`) run by the installer as root on a
  host with nothing to lose; the same code runs in the owner-run cutover.

## Not changed by this ADR

(As first written; #554 above changes `install.sh` for new hosts.) Runtime on Jarvis, `install.sh`, Compose files, deploy units, firewall rules,
backups, AGENTS.md, and the HAVEN-INF-008 row. The ADR-0008 and ADR-0011
amendments are made separately (#531).

## Implementation status (2026-12-22, #556)

Facts only; no decision above changes. Each row names its evidence.

| Stage | What is true |
| --- | --- |
| Implemented (source, merged) | Stage 1 rehearsal harness and run ([#535](https://github.com/jimbobsyouruncle/haven/issues/535); results above). Stage 2 seams and the read-only Docker proxy ([#532](https://github.com/jimbobsyouruncle/haven/issues/532), PR #542). Stage 3 ledger re-ownership, reversal and restore mapping ([#533](https://github.com/jimbobsyouruncle/haven/issues/533), PR #541), root-owned data directories ([#543](https://github.com/jimbobsyouruncle/haven/issues/543), PR #546) and one owner-set `HAVEN_USERNS_BASE` source ([#544](https://github.com/jimbobsyouruncle/haven/issues/544), PR #548). Cutover tooling `scripts/userns-cutover.sh` and the pre-cutover source fixes (PRs #551, #552, #553). Default for new installs ([#554](https://github.com/jimbobsyouruncle/haven/issues/554), PR #557, merged 2026-12-22, `3ca3062`). |
| Deployed | Jarvis was cut over by the owner on 2026-12-22 ([#534](https://github.com/jimbobsyouruncle/haven/issues/534)); Haven runs with `userns-remap` on (base 196608). The remap is the default for a new, empty host through `install.sh` (#557), deployed to Jarvis, which needed no step. |
| Verified | Rehearsal rows R1 to R12 and the real images (Caddy, Ollama, Open WebUI) passed across two owner runs on Jarvis's isolated second daemon on 2026-12-22 (results above). Cutover evidence from the owner on #534: the data has its mapped owners and Docker reports the remap on; the main containers and Canvas healthy after a reboot and the assistant's Hermes started; `doctor.sh` 98 passed, 1 warning, 0 failures; browser checks passed (sign-in, Status page, apps, Canvas after a password reset); a backup started from the console succeeded (`backup_success` at 2026-12-22T17:10:55Z). Afterwards, `doctor.sh` on 2026-12-22 reported 99 passed, 0 warnings, 0 failures with "Runtime mode: userns-remap (mapped-ID base 196608)" and the status, auth, admin console and Canvas checks passing ([#555](https://github.com/jimbobsyouruncle/haven/issues/555) closing comment). New-install logic (new host, re-run on a remapped host, an existing rootful host left alone, an id-range conflict) is covered by `scripts/test-userns-setup.sh` and the cutover and root tests in CI (#554 closing comment). |
| Fixed during the cutover | The status page refused its old socket, and Canvas refused the old firewall rules until a reboot (both now in `userns-cutover.sh`, #553); `haven-persona-start.service` timed out building the assistant's image the first time (limit raised, #553). |
| Rollback | The planned `rollback` (reverse the ledger, restore `daemon.json`, start the previous images) needed the old Docker image store. **Owner statement in #556 (2026-12-22): rollback was dropped and the old image store was deleted on 2026-12-22.** No issue comment or merged PR records the deletion. `scripts/userns-cutover.sh` on main still has a `rollback` subcommand, so treat it as unavailable on Jarvis. #534 itself said `rollback` was never exercised under the remap. After the deletion, the only way back is a restore from the encrypted backup by owner decision (ADR-0006). |
| Unproven | **A real fresh install on a new host (or a throwaway VM or spare Pi) has not been run** (#554: "the first new-host install or restore is its first real run"). **A full recovery has not been run under the remap**: `rollback` was never exercised and is now unavailable, and the restore test under the remap had not yet run when #534 closed (the weekly timer, Saturdays 05:30, was to run the next one; the 2026-12-22 restore tests on #523 ran before the cutover). `restore.sh` after the cutover and `backup/restore.sh --latest` onto a new host are untested. Canvas, Hermes and the status application were not part of the rehearsal; Canvas and Hermes were seen healthy only after the real cutover. R11 (`SO_PEERCRED` shows the mapped uid to a root listener) passed in the rehearsal; an admin-console operation under the live remap is not separately recorded on #534, only that `doctor.sh` reports the console running and healthy. The daemon and socket stay root (accepted residual risk, decision 2). The host leftovers from #534 (remove the old image store; delete `/root/hermes-agent-20261216-090837.tar.gz`) are owner actions on the host and are not recorded here as done, except the image-store deletion the owner states in #556. |
