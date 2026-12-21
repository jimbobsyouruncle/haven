# ADR-0013 — Rootless container runtime: options and feasibility

**Status: Proposed.** No owner decision has been made. This document compares
options and recommends one, and it lists the decisions the owner must make
(see [Owner decisions needed](#owner-decisions-needed)). It changes no code,
`install.sh`, Compose file, deploy unit or host path, and **nothing here is
implemented, deployed or runtime-verified**. Nothing was run on a Pi 5 or
against any container runtime for this document: every verdict below comes from
reading the source named beside it, plus general knowledge of the runtimes,
and is a claim to be tested by the scratch-Pi gate, not evidence.
**Issue:** [#522](https://github.com/jimbobsyouruncle/haven/issues/522)
(owner request 2026-12-21).
**Related:** HAVEN-INF-008 in the [decision register](../DECISIONS.md) (target:
rootless workers, PoC pending), [ADR-0008](0008-persona-runtime-isolation.md),
[ADR-0009](0009-web-admin-console.md),
[ADR-0011](0011-persona-encryption-at-rest.md),
[ADR-0006](0006-installation-root.md) and the
[migration gates](../MIGRATION.md) ("validate isolation, networking, Caddy
reachability, volumes and recovery on ARM64 before replacing the existing
runtime. Preserve the existing deployment until its replacement is verified").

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

## Staged migration plan (proposed; follow-up issues are not filed)

At most four follow-ups, one lane each. Each states its own rollback. The
rootful deployment stays installed and runnable throughout.

1. **Scratch-Pi feasibility gate (lane B/operations, no Jarvis).** On a
   separate Pi 5 with the same OS image, install Docker rootless and record
   sanitized evidence for: **G1** Docker version and ARM64 support, cgroup v2
   delegation of `memory`, `cpu`, `pids`, unprivileged ports 80/443 bound by
   Caddy; **G2** a request from an untrusted address *not* in the allowlist is
   refused by `trusted_only` through the chosen port path, and a trusted
   tailnet address is still seen as itself; **G3** a host-level or in-namespace
   firewall rule takes effect: a persona container cannot reach another
   persona, the host gateway, or (with internet off) the public internet;
   **G4** two containers reach each other on a user network and a fixed
   address pin holds; **G5** a volume is owned by the expected mapped UID and a
   persona with the traversal change cannot read another persona's data;
   **G6** an fscrypt directory unlocks before the daemon starts it, using a
   system unit ordered after `haven-persona-keys.service`; **G7** `pause` and
   `unpause` work; **G8** backup capture and a restore into the mapped
   ownership both complete. Output: pass/fail per gate. Exit: all pass, or the
   owner picks D (or B).
   *Rollback:* none needed, nothing on Jarvis changes.
2. **Runtime-neutral seams on the existing rootful runtime (lane A or C).** One
   variable for the socket path replacing the seven literals and the bare
   `docker` calls, a firewall-entry abstraction that can target a named
   namespace, the ownership/traversal model written down and checked by
   `provision-persona.sh --check`, and `doctor.sh` checks of the active
   runtime. No behaviour change on rootful; shipped by the normal owner-merge
   deployment. *Rollback:* revert the PR (ADR-0006).
3. **Full-stack conformance on the scratch Pi (lane B).** The whole Compose
   stack, persona create, start, archive, delete, restore, the admin console
   and agent, the backup timers and Canvas, on rootless, including every
   negative test in ADR-0008/0009/0011 and an ARM64 CI job for what can run
   in CI. *Rollback:* none on Jarvis.
4. **Jarvis cutover (operations, separate owner approval).** Direct
   production operation under ADR-0006: take and verify a backup, stop the
   rootful stack, install the rootless runtime and its system unit, apply the
   recorded ownership mapping, start Caddy first, verify G2 and G3 on the live
   host, then personas. Rootful Docker stays installed but disabled; the
   previous images, the rendered `docker-compose.yml` and the ownership ledger
   are kept. *Rollback:* stop the rootless unit, reverse the ownership map from
   the ledger, enable and start rootful Docker and the previous units; if data
   is damaged, restore from the encrypted backup by owner decision (ADR-0006).
   The window includes downtime and re-pull or rebuild of images.

## What would break (summary)

- Docker socket users: `status` (group and socket path), the seven scripts, the
  backup pause/resume helper, `install.sh` and the Canvas supervisor.
- The admin agent: socket path and the Docker-root cleanup claims in
  ADR-0009.
- Caddy: low-port binding, and the client IP the allowlist and `forward_auth`
  rely on.
- Backups: ownership metadata and restore mapping.
- fscrypt ordering: a user-manager daemon can start before unlock.
- ADR-0008 wording: "distinct non-reused host UID" must be reinterpreted for a
  single daemon user with mapped ranges. This ADR does not change ADR-0008.

## Feasibility evidence

The issue's optional step 4 (a CI or local script that starts a rootless runtime
on ARM64 and demonstrates Caddy on 80/443, container-to-container networking, a
firewall rule taking effect and a mapped-UID volume) was **not run and not
added**. It needs a workflow or a scratch host and belongs to follow-up stage 1;
adding it would also be lane B. Recorded state: the author's workstation has no
container runtime and is not ARM64, so nothing was executed; all verdicts above
are source analysis.

## Owner decisions needed

The issue records none of these. They are not made here.

1. **Option.** Choose the direction: A (gated), D (stay, accept risk), B, or C.
   Recommended: A gated by the scratch Pi, with D until then.
2. **Scratch hardware.** Approve use of a separate Pi 5 for stage 1, and who
   runs it (the gate is operational, not agent work on Jarvis).
3. **Client-IP policy.** If a source-preserving path cannot be verified, choose
   between abandoning A, a rootful-edge-only mixed mode, or accepting that the
   allowlist is bypassed (not recommended; it would be a security regression
   needing the security escalation under AGENTS.md).
4. **Single daemon user.** Accept one daemon user for all personas (with mapped
   subordinate ranges) as satisfying ADR-0008, or require per-persona daemons
   (A′), or require that ADR-0008 be amended first.
5. **Directory modes.** Whether the persona data layout may change from
   `root:root 0700` parents to a layout the daemon user can traverse
   (ADR-0008 and ADR-0011 verify `0:0:700` today).
6. **Low-port sysctl.** Accept a host-wide `ip_unprivileged_port_start=80`, or
   require a narrower mechanism.
7. **Backup compatibility.** Accept that restoring pre-migration snapshots
   needs a mapping step, or require a compatibility rehearsal first.
8. **Follow-ups.** Approve filing the four stages (not filed here) and their
   order, and whether this ADR is ratified, amended or deferred. HAVEN-INF-008
   is unchanged by this proposal.

## Not changed by this ADR

Runtime on Jarvis, `install.sh`, Compose files, deploy units, firewall rules,
backups, the status of ADR-0001 through ADR-0012, and the HAVEN-INF-008 row.
