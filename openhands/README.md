# openhands/ — Agent Canvas runbook and retired-service notes

> **The legacy OpenHands 1.10 service is retired** ([ADR-0012](../docs/haven/adr/0012-retire-legacy-openhands.md)).
> Its compose overlay, derived agent-server image build, control script, sandbox git
> config and prompt templates are removed from the tree. The published images are not
> deleted from the registry, and `OPENHANDS_STATE_DIR` and
> `${OPENHANDS_WORKSPACE}/conversations/` stay on the host until a separately approved
> deletion (ADR-0012 step 4). To bring the service back, revert the retirement PRs.

| File | Purpose |
|---|---|
| `canvas-ingress.caddyfile` | Authenticated Canvas ingress snippet |
| `scripts/test-canvas-offline.sh`, `scripts/test-canvas-personas.*` | Offline Canvas qualification tests |
| `AGENTS.md` | Standing instructions for maintenance agents |

The rest of this page is the Agent Canvas runbook.

---
## Agent Canvas qualification (#235)

Run the [offline smoke test](scripts/test-canvas-offline.sh) on a disposable Linux
ARM64 qualification host with local rootless Podman, OpenSSL, and cgroup v2 resource
delegation. Pass `--pull` to preload the pinned Canvas and Caddy images and build the existing
Haven auth image using the qualification host's approved network access. Omit it
when all three images are cached locally.

```bash
bash openhands/scripts/test-canvas-offline.sh --pull
```

The pin identifies Canvas 1.42.0 and its bundled Agent Server 1.62.0, Automation Server,
and ingress from the [inventory](https://github.com/jimbobsyouruncle/haven/issues/234).
The probe runs the bundled entrypoint in a disposable container with one private
synthetic persona mount and no published ports, external network, engine socket,
production state, or provider credentials. It checks the host identity and mount,
the UI HTML and client asset through ingress, rejects missing and invalid session
keys at the Agent Server, and creates a local worktree from a synthetic Git commit.
The disposable API key is scoped to that one container. The CPU and memory limits
match the existing controller defaults.

The bundle places the UI, services and agent tools in one container. Its session
key is a backend credential. A successful probe would establish bundle compatibility
and the offline fixture boundary only. Production activation requires a demonstrated
persona runtime boundary, authenticated browser and WebSocket behavior behind
Haven access controls, and fail-closed dedicated RunPod routing for restricted
content, including ACP subprocesses, telemetry and provider failure. Exercise
GitHub with scoped credentials and verify optional Hermes delegation independently
of direct Canvas use. Measure sustained workload behavior on a 16 GB Pi alongside
the existing stack. Keep the external network disabled for this probe while those
paths are qualified separately.

Before cutover, retain verified immutable legacy controller and sandbox images
and a consistent backup of legacy OpenHands state. Rehearse restoring the legacy
state with those images. Canvas starts with fresh state for qualification. Settings,
provider secrets and conversation history require a separately verified export or
import path before reuse. Rollback should restore the legacy wiring and its own
state without copying Canvas state over it. See the existing
[backup and restore procedure](../backup/README.md).

### Authenticated ingress and task execution

The bundled image entrypoint does not forward the VM launcher's `--public`
argument. With this pin, supplying only `LOCAL_BACKEND_API_KEY` skips the
entrypoint branch that exports the key to Agent Server. The probe sets the
documented Agent Server variable, `OH_SESSION_API_KEYS_0`, directly and checks
both the bundled ingress and the direct Agent Server listener. Neither listener
is published. The bundle's separate auth-required listener is for upstream tests.
The proxy fixture uses Haven's existing auth image and the Caddy runtime pin
with `forward_auth` against `/verify` and a separate synthetic Canvas grant using
Caddy Basic authentication. It checks browser, API and WebSocket upgrade denials,
including a valid Haven cookie without a Canvas grant. The fixture strips both
ingress credentials before proxying and checks that the Agent Server still
requires its own session key. The test creates a conversation in the synthetic
worktree and checks that the authenticated event socket returns conversation
state through Caddy. An invalid backend key must close the socket before it
receives conversation data. The fixture checks for absent host port mappings
and refused connections on the backend ports from a separate network namespace.
The probe trusts a disposable local TLS certificate. The production auth snippet is optional
globally, so a Canvas site would require an authenticated HTTPS configuration to
exist before rendering the route. Canvas and its backend ports would stay off host
port mappings and shared application networks. Test both layers independently.
[Upstream self-hosting modes](https://docs.openhands.dev/openhands/usage/agent-canvas/backend-setup/vm)

The [Canvas ingress snippet](canvas-ingress.caddyfile) is exercised by the
ARM64 fixture and can be imported by a dedicated HTTPS site. It takes the
Haven auth upstream, the private Canvas ingress upstream, and the Canvas grant
username. Caddy must receive the separate bcrypt hash as `CANVAS_PASSWORD_HASH`.
The route verifies the Haven session first and strips both ingress credentials
before proxying. The Canvas session API key uses its own header.

The snippet is inactive in Haven's installed Caddy configuration. Before
enabling it for public work, qualify the effective deployment with the required
GitHub and inference routes enabled. For side-by-side
activation, give Canvas a fresh persona state directory. Keep the legacy
OpenHands state and Hermes setup available for rollback. Rehearse withdrawing
the Canvas route and stopping its runtime while retaining its state for
recovery. Any later import of legacy data needs a supported export/import path
and separate approval for destructive changes.

### Public deployment acceptance

The canonical installer enables Canvas only with `CANVAS_ENABLED=on` and
authenticated Haven TLS. The pinned ARM64 container has no published ports.
An isolated bridge connects Caddy to Canvas port 8000. A separate bridge
permits outbound public IPv4 HTTPS and DNS to the configured public resolvers.
Host input/output, peer networks, private and on-link IPv4 destinations, routed
DNAT, and IPv6 are denied. Public package mirrors must support HTTPS. The
policy allows ordinary public HTTPS destinations, with GitHub and provider
permissions enforced by the credentials provisioned for the persona.

`haven-canvas.service` verifies both bridges and the firewall before creating
the transient startup grant. Docker cannot auto-restart Canvas. The unit also
checks policy and container identity periodically and removes its grant,
disconnects egress, and stops Canvas on failure. Both the host mangle and
filter tables enforce the policy. Drift in one table leaves the other
enforcing it while the supervisor stops Canvas. The checks run every two
seconds plus command latency. Simultaneous removal of both host policies is
outside the sandbox boundary.

After a supervisor failure, systemd waits 30 seconds before retrying the full
startup gate. This continues through extended outages. A trial reports ready
only after the container is healthy and the firewall check succeeds. A failed
policy check never grants startup. If the uplink returns with a different
policy or firewall rules have drifted, Canvas stays unavailable pending
operator diagnosis.

Check `sudo journalctl -u haven-canvas.service -o short-monotonic` for the
failed gate and `sudo /opt/haven/doctor.sh` for health and active firewall
verification. `systemctl stop haven-canvas.service` cancels pending retries.
The backup hold also blocks startup. Backup release resumes an enabled
supervisor that was active or starting/retrying before capture.

After the setup helper has been deployed to the canonical Haven host, prepare
Canvas as root:

```sh
sudo /opt/haven/scripts/setup-persona.sh canvas canvas
```

The first argument identifies the persona and the second selects the application.
The current installer supports only Canvas on `haven-canvas`. Applications added
in the future can use the same provisioned persona UID/GID and authorized
storage. `provision-persona.sh` owns the identity and storage reservation. If an
existing Canvas account or storage has no matching reservation, have the owner
review adoption before proceeding. Keep the existing `980:980` identity and
private data on Jarvis.

Setup requires existing Haven TLS and authentication and the `htpasswd` utility
(from `apache2-utils` on Debian) when setting a password. It prompts through the
terminal, saves the bcrypt grant and generated keys in the protected stack
environment, and preserves existing credentials on rerun. Use
`sudo /opt/haven/scripts/setup-persona.sh canvas canvas --check` for read-only
verification. Use `--rotate` to replace the Canvas password and Agent Server
key together. Rotation takes effect on deployment and clients must use the new
credentials. The settings-encryption key is retained for backup and recovery.

Point `canvas.<TLS_DOMAIN>` at the existing Haven HTTPS endpoint on the
authorized network. The next eligible owner-merge deployment applies the
prepared configuration through the existing installer and Canvas supervisor.
After activation, enter the authorized provider credential in Canvas. If GitHub
access is needed, separately provision a credential scoped to the approved
repositories and Git operations. Keep credentials out of clone URLs and
worktrees. Use a workspace under `/projects` for persistent checkouts.

The container entrypoint derives its settings and conversation paths from
`HOME=/persona`. The bundled Canvas client sends an absolute working directory
under `/home/openhands/.openhands/agent-canvas/workspaces` when starting a
conversation without a project. Haven binds the existing private
`canvas_data/persona` directory at both `/persona` and
`/home/openhands/.openhands`. The second bind also replaces the image's
anonymous volume at that path. Default workspace files therefore land under
`canvas_data/persona/agent-canvas/workspaces` on the host. Settings,
conversation records, and the settings-encryption key keep their existing
locations. [Upstream Docker persistence](https://docs.openhands.dev/openhands/usage/agent-canvas/setup)

For Jarvis's reported first-conversation permission error, no one-time
migration is required. Let the normal owner-merge deployment recreate Canvas,
then start a new conversation without selecting a workspace. If a separate
installation previously wrote files into the old anonymous Docker volume,
preserve that volume before deployment and arrange a reviewed copy of those
files into the persona workspace directory. The normal deployment does not
import anonymous volume contents.

After deploy:

1. Start a conversation without selecting a workspace. Create a disposable
   file, reopen the conversation, and confirm the file is still readable and
   the event socket delivers events over HTTPS. Repeat with a missing Haven session, Canvas
   grant, and Agent Server key independently and confirm access is denied.
2. From the host, LAN, and a separate persona with its normal egress enabled,
   verify the Canvas and Agent Server listeners cannot be reached directly.
   From Canvas, verify denial of peer state, credentials, checkouts, and
   services with the intended GitHub and inference destinations enabled.
3. Use an authorized public repository and a selected provider to clone, make
   and test a small change in a worktree, and exercise writing a feature branch
   to a designated test repository. Verify the same GitHub credential is denied
   write access outside its grant. Keep credentials and conversation payloads
   out of evidence.
4. Run a normal independent Hermes workflow while Canvas is active. Test
   delegation separately if the installed integration supports it.
5. On the Raspberry Pi 5, record idle and sustained-workload Canvas CPU and
   memory, alongside host memory headroom and Hermes responsiveness. Rehearse
   withdrawing the Canvas route and stopping its runtime. Confirm legacy
   OpenHands and Hermes are still usable and Canvas state is retained.

Use `systemctl stop haven-canvas.service` to stop Canvas immediately. To
withdraw the hostname and disable startup on subsequent boots, set
`CANVAS_ENABLED=off` and render the stack through the normal deployment path.
Preserve `canvas_data` and the protected state key for rollback. The existing
encrypted nightly system backup cold-captures the Canvas persona and project
trees and their settings key. When Canvas was running, capture restarts it
through the firewall-verified supervisor after copying. Verify one complete
capture and scratch rehearsal before relying on regular Canvas activation.
See [Canvas backup and recovery](../backup/README.md#agent-canvas-cold-capture).

### Offline persona execution boundary (#275)

The ARM64 workflow also starts two disposable workloads using the pinned Canvas
image. Each workload runs under a distinct unprivileged host UID/GID and mounts a
single private synthetic state directory. Each uses its own checkout, credential
and loopback Git ref service. The fixture checks the observed host identities,
mounts, capabilities, repository grants, and denial of peer files, execution and
services before and after container recreation. CI prints the tested revision,
synthetic host IDs and grant outcomes. The repository credential probes use
disposable tokens with read-only access to synthetic Git refs.

The fixture uses a Node workload from the Canvas image with external networking
disabled. The existing bundle probe exercises Haven and Agent Server
authentication independently. The entrypoint probe checks an unprivileged host
identity and a private test mount. Qualifying cross-persona network enforcement,
shared services, scoped GitHub credentials and independent Hermes operation in
the integrated configuration remains part of #235.

The bundled local runtime shares its container with Canvas services. Qualify it
against the approved [persona boundary](../docs/haven/adr/0008-persona-runtime-isolation.md):
verify the effective host UID/GID, private storage and credentials, cross-persona
filesystem and network denial, repository credential scope, and independent
user authorization. Apply stronger task isolation where tasks require mutually
exclusive access under [ADR-0001](../docs/haven/adr/0001-project-scoped-coder.md).
Upstream per-conversation Docker requires engine access from the outer server,
and the documented selectable runtime can fall back to local execution. Keep
container-management sockets outside agent-accessible workloads and verify denial
of unauthorized execution when a required isolated worker is unavailable.

Restricted work also requires enforced dedicated RunPod routing for Canvas and
ACP, including ancillary model calls, with negative tests for endpoint outage,
revoked credentials, unapproved egress and provider fallback. The existing RunPod
chat client covers the Open WebUI path. Keep restricted tasks disabled until
Canvas and ACP enforcement is verified.
[Upstream conversation runtime](https://docs.openhands.dev/openhands/usage/agent-canvas/backend-setup/docker-execution)
