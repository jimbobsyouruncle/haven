# Haven

Haven's canonical repository is `jimbobsyouruncle/haven`. Environment variables,
service names and host paths retain their working compatibility names. See the
[presentation and compatibility decisions](docs/haven/rename/PRESENTATION.md).

**A private, self-hosted AI platform that runs small models locally on a Raspberry Pi and borrows a cloud GPU only when it needs one — then shuts it off automatically.**

[![Deploy Control Plane](https://github.com/jimbobsyouruncle/haven/actions/workflows/deploy.yml/badge.svg)](https://github.com/jimbobsyouruncle/haven/actions/workflows/deploy.yml)
![Platform](https://img.shields.io/badge/platform-Raspberry%20Pi%204%20%7C%205-c51a4a)
![License](https://img.shields.io/badge/license-MIT-blue)

---

## What this is

Most self-hosted AI setups force a choice: run small models you own on hardware you control, or use large capable models on someone else's servers with your data in their logs.

This project refuses the tradeoff. A Raspberry Pi in your house runs the chat interface, stores every conversation, runs isolated assistant personas with their own Hermes memory, and holds your document library. Small models answer directly on the Pi. When you need real capability, a GPU server wakes up in the cloud, joins your private network, answers, and switches itself off after fifteen idle minutes — billing you for the minutes used rather than the hours available. An optional OpenRouter integration provides a serverless fallback when spinning up the dedicated GPU isn't necessary.

Your RunPod prompts travel over an encrypted private network. The cloud server keeps no logs. Nothing is stored anywhere except on the disk in your Pi.

**Concretely, that means:**

- Conversations, documents, embeddings, and agent memories live on your hardware and never leave it.
- A 32-billion-parameter coding model on demand, typically a few dollars a month rather than a fixed subscription.
- Optional fallback to OpenRouter for fast, serverless cloud inference without cold boots, for ordinary chat. See [current and target guarantees](#inference-and-recovery-current-and-target-guarantees) for sensitive and restricted work.
- Autonomous workflow orchestration and persistent long-term memory via per-persona Hermes Agents.
- No public ports and no port forwarding. The proxy is the one listener that faces the
  LAN and the tailnet: port 80 always, plus port 443 when TLS is on. Nothing is
  published to the internet unless you forward it yourself.
- Push to `main` and your Pi updates itself, without ever touching your data.
- Streamlined local DNS: `yourdomain.com` for chat, `status.` for health, and `<persona>-<app>.` for persona apps. Agent Canvas is one of those persona apps ([persona guide](persona-apps/GUIDE.md#agent-canvas-first-use)).
- Nightly (03:15) encrypted backups to Cloudflare R2 covering chats, documents, vectors, memories, connections, pipes, and settings — a failed disk is an inconvenience, not a catastrophe. The Haven recovery targets are [not yet met](#inference-and-recovery-current-and-target-guarantees).

---

## How it works

```
+──────────────────────────────────────────────────────────────────+
|  YOUR HOME                                                       |
|                                                                  |
|  +────────────────────────────────────────────────────────────+  |
|  |  Raspberry Pi  ::  local control plane                     |  |
|  |                                                            |  |
|  |   Open WebUI ---- chat UI, history, documents              |  |
|  |   Personas    -- isolated Hermes memory, skills and files  |  |
|  |        |                                                   |  |
|  |        +---> Ollama ---- small models, runs on the Pi      |  |
|  |        |                                                   |  |
|  |        +---> runpod_pipe.py --+                            |  |
|  |        +---> OpenRouter API --|--> (Serverless fallback)   |  |
|  |                               |                            |  |
|  |   ./webui_data  ./ollama_data  ./<persona>_data            |  |
|  +───────────────────────────────┼────────────────────────────+  |
+──────────────────────────────────┼───────────────────────────────+
                                   |
                    Tailscale encrypted mesh (100.x.x.x)
                     no internet-inbound ports, WireGuard tunnel
                                   |
+──────────────────────────────────┼───────────────────────────────+
|  RUNPOD CLOUD                    V                               |
|  +────────────────────────────────────────────────────────────+  |
|  |  GPU pod  ::  cloud inference plane                        |  |
|  |                                                            |  |
|  |   start.sh ---> joins tailnet ---> vLLM (32B model)        |  |
|  |            +--> idle watchdog ---> self-shutdown @ 15min   |  |
|  |                                                            |  |
|  |   logging disabled . stopped by default . pay per minute   |  |
|  +────────────────────────────────────────────────────────────+  |
+───────────────────────────────────────────────────────────────+
```

**A request to the cloud model, end to end:**

| # | What happens | Roughly how long |
|---|---|---|
| 1 | You pick the cloud model and send a message | — |
| 2 | The pipe confirms the destination is inside your private network | instant |
| 3 | The pipe asks RunPod to resume the stopped pod | 2–5 s |
| 4 | The pod's `start.sh` (from the `runpod-hybrid-worker` repository) joins Tailscale, arms the watchdog, launches vLLM | 30–60 s |
| 5 | The pipe polls until the model reports ready | 2–5 min (cold) |
| 6 | Your prompt streams over the tunnel; text appears as it's written | — |
| 7 | 15 minutes idle → the pod stops itself, billing ends | automatic |

Cold starts are the honest cost of this design. Subsequent messages in the same session are immediate, because the pod is already warm and the watchdog counter keeps resetting while you work. If you prefer to bypass the cold start entirely for a quick query, the OpenRouter fallback provides instant access to cloud models on a per-token basis.

### Networks and ports

The Compose files and the host scripts define several Docker networks. Containers on one network reach each other by service name (for example, Open WebUI talks to Ollama at `http://ollama:11434`).

| Network | Defined in | Members | Purpose |
|---|---|---|---|
| `haven` | `docker-compose.yml` (the Compose default, `name: haven`) | Ollama, Open WebUI, status, auth, the proxy | Normal service-to-service traffic. Not isolated from the host |
| `haven-admin` | `admin/docker-compose.admin.yml` (`internal`, `172.28.250.0/28`) | Caddy (`.2`), the admin console (`.3`), the status service (`.4`) | The console's only peers. No route off the host |
| `haven-persona-proxy` | `docker-compose.yml.tmpl`, TLS render (`10.231.32.0/29`) | Caddy only | Caddy's way into persona apps; the persona firewall matches its interface. With Matrix on and the login enabled, the Hermes of a connected persona also reaches Caddy here, on port 8009, for the Matrix client and media paths only ([ADR-0015](docs/haven/adr/0015-matrix-chat.md)) |
| `haven-persona-<name>` | created per persona by the persona scripts (`scripts/persona-firewall.py`), outside Compose | that persona's apps | One bridge per persona; the firewall denies cross-persona traffic |

The internal `coder-net` (`haven-coder`) network, which existed only so Hermes could reach the legacy OpenHands API, was removed with that retired runtime ([ADR-0012](docs/haven/adr/0012-retire-legacy-openhands.md)).

Host ports, and who can reach them:

| Service | Host bind | Reached by |
|---|---|---|
| Open WebUI | `127.0.0.1:3000` | the Pi only (SSH tunnel; the LAN and tailnet use Caddy) |
| Ollama | `127.0.0.1:11434` | the Pi only |
| Caddy proxy | `80` on all interfaces | your browser, on the LAN and the tailnet |
| Caddy proxy | `443` on all interfaces, only when `TLS_ENABLED=yes` | your browser, on the LAN and the tailnet |
| Status service | none (behind Caddy) | the proxy and, on the internal `haven-admin` network, the console |

Since [#555](https://github.com/jimbobsyouruncle/haven/issues/555) only the proxy publishes a non-loopback port; `scripts/test-compose-ports.py` fails CI otherwise. If Caddy breaks, reach Open WebUI through an SSH tunnel ([troubleshooting](docs/TROUBLESHOOTING.md)).

**Sandbox port containment.** `scripts/sandbox-firewall.sh` keeps a tagged rule set in Docker's `DOCKER-USER` chain that keeps containers on the default `docker0` bridge off the LAN, the tailnet and the stack bridges, with one port-scoped exception for DNS (UDP and TCP 53). It was written for the retired OpenHands sandboxes; their app control-path ACCEPTs are deleted on deploy (ADR-0012). `haven-firewall.service` re-applies it on every boot, and `install.sh` and `scripts/deploy-remote.sh` on every deploy. It never flushes the chain or deletes a rule outside its own set, and `./doctor.sh` warns, never fails, when a rule is missing. See [SECURITY.md](SECURITY.md#sandbox-port-containment) and [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md#sandbox-ports-reachable-from-the-lan).

---

## Performance on a Raspberry Pi 5

**Short answer: yes, a Pi 5 with 16 GB is comfortably enough** — but not for the reason most people assume, and the extra RAM does not buy what you might expect.

### The real constraint is memory bandwidth, not capacity

The Pi 5's LPDDR4X provides roughly 17 GB/s. Generating one token requires reading *every* model weight once, so throughput is capped at approximately `bandwidth ÷ model size`, no matter how much RAM you have:

| Local model | Throughput | Verdict |
|---|---|---|
| 1B (`llama3.2:1b`) | ~17–21 tok/s | Very responsive |
| **3B (`llama3.2:3b`)** | **~5–8 tok/s** | **Sweet spot — recommended default** |
| 7–8B | ~1–3 tok/s | Fits in 16 GB, too slow to chat with |

Sixteen gigabytes removes the *capacity* limit on an 8B model but not the *bandwidth* limit, so it still runs at reading-pace-or-slower. This is precisely the problem this architecture solves: run a 3B model locally for fast, private, everyday work, and hand anything demanding to the GPU pod or OpenRouter, where a 32B model runs at conversational speed.

### What the extra RAM actually buys you

| Benefit | Why |
|---|---|
| **30-minute model keep-alive** | Room to keep a model resident far longer, so follow-up questions skip the multi-second reload. `install.sh` sets this automatically at 16 GB |
| **16k context instead of 4k** | Ollama silently caps *every* model at 4096 tokens unless told otherwise. More RAM affords a bigger KV cache |
| **Comfortable document embedding** | Open WebUI's most memory-hungry operation gets 3 GB of headroom |
| **No swapping** | Everything stays resident, which matters enormously when swap means writing to storage |

### Storage: NVMe is the assumed baseline

After model choice, storage is the biggest performance factor, and this project assumes NVMe.

| | NVMe via PCIe HAT | SD card |
|---|---|---|
| Model load (first response) | Fast — a few seconds | Several times slower |
| Vector DB sustained writes | Comfortable | Wears the card out, often within months |
| Swap behaviour, if it happens | Survivable | Punishing |

On NVMe, the 30-minute keep-alive that `install.sh` configures at 16 GB matters less for the *first* load and more for avoiding repeats — but either way the cold start stops being something you notice.

`install.sh` and `doctor.sh` detect the storage type automatically and report it; no configuration is needed.

### What this project tunes for you

`install.sh` detects your RAM and sets enforced Docker memory limits, CPU shares that leave a core free for the UI, context length, keep-alive, and KV-cache quantisation. Nothing to configure by hand.

> **A correction worth knowing about:** earlier versions of this project set `OLLAMA_MAX_VRAM`, computed from a careful RAM budget. That variable was **never honoured by Ollama and has since been removed upstream** — it was pure placebo. Memory is now capped with real, kernel-enforced Docker limits.

## Addresses

During setup, `install.sh` configures a local domain (e.g., `yourhostname.com`). The chat, orchestration and status services route through a Caddy reverse proxy using local DNS:

| URL | What it serves | Who can reach it |
|---|---|---|
| `http://yourhostname.com/hub` | TLS on: redirects to `https://hub.<TLS_DOMAIN>/`, a page of links to what you can open. TLS off: a plain-text note | LAN + tailnet |
| `http://yourhostname.com` | Open WebUI (The chat interface) | Anyone (it has its own login) |
| `http://status.yourhostname.com` | Small health API (`/status/api`); the status page is in the admin console | LAN + tailnet |
| `http://yourhostname.com/ollama/` | Local model API, for scripts | LAN + tailnet |
| `http://yourhostname.com/health` | One word — `ok`, `warn`, or `fail` | Anyone |

> **DNS Note:** `install.sh` will check if your chosen domain resolves to the Pi's IP address and provide exact Pi-hole A-Record configurations if it doesn't.

## Hermes Agent

**Hermes Agent** runs per persona: each persona that declares the `hermes` app gets its own container, memory, skills and keys, kept in that persona's own storage. There is no shared Hermes service (retired in #565). See [persona-apps/GUIDE.md](persona-apps/GUIDE.md) and [hermes/README.md](hermes/README.md). If an older install left `hermes_data/` behind, no deploy deletes it.

## Personas and the admin console

A **persona** is an isolated assistant workspace: its own reserved Unix identity, private storage, Docker network and apps (Hermes, FileBrowser and other reviewed apps from `persona-apps/`), behind the Haven login at `<persona>-<app>.<TLS_DOMAIN>`. The owner runs them from a browser; nothing routine needs SSH. Each topic below is a short pointer to the guide that holds the steps.

- **Personas.** Create, change, disable, archive and restore from the console, or from the command line. Steps: [persona operator guide](persona-apps/GUIDE.md); the app catalog and rules: [`persona-apps/README.md`](persona-apps/README.md); design: [ADR-0008](docs/haven/adr/0008-persona-runtime-isolation.md).
- **Admin console.** Owner-only, at `https://admin.<TLS_DOMAIN>` (TLS must be on). It shows the status page and doctor results, and starts a backup. The `haven-admin` container has no Docker socket and no secrets; it asks a root host agent on a Unix socket to run a fixed list of existing persona scripts. See [`admin/web/README.md`](admin/web/README.md), [`admin/agent/README.md`](admin/agent/README.md) and [ADR-0009](docs/haven/adr/0009-web-admin-console.md). The status page lives here; `status.<TLS_DOMAIN>` is only a small health API ([`status/README.md`](status/README.md)).
- **Persona encryption.** Every new persona is encrypted at rest (fscrypt, one key per persona, wrapped with the Pi 5 device key, unlocked at boot) and creation is refused until the host steps are done. Those steps are owner-run and some are irreversible; `./doctor.sh` and the console's Encryption page list what remains. This does not cover Open WebUI chats or other shared data. See [ADR-0011](docs/haven/adr/0011-persona-encryption-at-rest.md) and [the guide](persona-apps/GUIDE.md#backups-and-recovery).
- **Secure delete.** Every delete is a secure delete: an encrypted persona or archive is crypto-erased (its key is destroyed), an unencrypted one is overwritten, which on flash storage is not a guarantee. Archive instead if you may want the persona back. See [Delete a persona or an archive](persona-apps/GUIDE.md#delete-a-persona-or-an-archive).
- **Removing personas from backups.** Backups keep a deleted persona until retention expires, unless you tick **Also remove from backups** on the delete page. A root unit then rewrites the snapshots and prunes; the console never holds backup credentials. See [Removing a persona from backups](backup/README.md#removing-a-persona-from-backups).
- **`userns-remap`.** Docker runs with user-namespace remapping, so a container breakout lands as an unprivileged mapped UID rather than host root; the daemon and socket stay root. A new, empty host gets it from `install.sh` (run as root); an existing host is moved only by the owner-run `scripts/userns-cutover.sh`, and a restore onto a new host starts with `sudo bash scripts/userns-init.sh` ([restore steps](backup/README.md#restoring)). Jarvis was cut over on 2026-12-22. A real fresh install on a new host and a full recovery under the remap have not been run. See [ADR-0013](docs/haven/adr/0013-rootless-container-runtime.md) and the [rehearsal guide](docs/haven/rehearsal-userns.md).

## Retired: legacy OpenHands runtime

The legacy OpenHands 1.10 service is retired ([ADR-0012](docs/haven/adr/0012-retire-legacy-openhands.md)); Agent Canvas, run as a persona app, is the coding path ([persona guide](persona-apps/GUIDE.md#agent-canvas-first-use)). It is no longer deployed, and new backups no longer capture its state. Its workspace clone and conversations stay on the host as retained data; deleting them needs a separate owner approval (not given). Delete its state directory, which holds a stored key, as `./doctor.sh` describes. `haven-prune.timer`, the old conversation quarantine sweep, is no longer installed, and `install.sh` stops and disables one that is still installed; `scripts/prune-conversations.sh` stays in the tree, unscheduled. `./doctor.sh` still warns about the size of the conversations directory ([troubleshooting](docs/TROUBLESHOOTING.md#the-disk-keeps-filling-with-conversation-directories)).

`haven-docker-prune.timer` is a separate, current job: it caps the Docker build cache daily at 04:35 so repeated rebuilds of the large stack images cannot fill the disk. It removes build cache only, never images, containers, volumes or bind-mounted data, and is set with `HAVEN_BUILD_CACHE_CAP` (default `15GB`).

## Prerequisites

Work through this section completely before running anything. Roughly 45 minutes end to end, most of it waiting for downloads.

### 1. Hardware

| Item | Minimum | Recommended | Notes |
|---|---|---|---|
| Raspberry Pi | Pi 4, 4 GB RAM | **Pi 5, 16 GB** | See [Performance](#performance-on-a-raspberry-pi-5). 16 GB buys longer keep-alive, bigger context, and comfortable embedding — not faster large models |
| Storage | 32 GB SD card | **256 GB+ NVMe SSD via the PCIe HAT** | Strongly recommended, not a nice-to-have — see below |
| Power supply | Official Pi PSU | Official Pi PSU | Underpowered supplies cause data corruption that looks like software bugs |
| Cooling | Heatsink | Active cooler | A throttled Pi makes embedding painfully slow |
| Network | Wired Ethernet | Wired Ethernet | Wi-Fi works, but wired is far more reliable for an always-on service |

> **Use an NVMe SSD.** This is the recommended baseline for this project, for two reasons. **Endurance:** the vector database writes constantly, and SD cards wear out under that load — often within months. **Speed:** models load several times faster, which is the difference between a first response that arrives in a couple of seconds and one that takes twenty.

**Already on NVMe?** Nothing to configure — `install.sh` detects it and `doctor.sh` confirms it. Two things worth verifying once:

```bash
findmnt -n -o SOURCE /            # should show /dev/nvme0n1p2, not mmcblk
sudo rpi-eeprom-config | grep BOOT_ORDER   # NVMe must precede SD in the order
```

If `BOOT_ORDER` still prefers the SD card, the Pi may silently boot from a stale card while the NVMe sits idle. `sudo raspi-config` → Advanced → Boot Order → NVMe/USB fixes it.

### 2. Operating system and readiness state

**Required:** Raspberry Pi OS (64-bit), Bookworm or newer. The 64-bit build is not optional — Ollama and the ARM container images will not run on 32-bit.

Verify you are 64-bit:

```bash
uname -m          # must print: aarch64
```

If it prints `armv7l`, you are on 32-bit and need to reflash with Raspberry Pi Imager, selecting **Raspberry Pi OS (64-bit)**.

**Bring the Pi to a ready state:**

```bash
# 1. Update everything
sudo apt-get update && sudo apt-get full-upgrade -y

# 2. Base tooling (sqlite3, rsync and restic support the backup subsystem)
sudo apt-get install -y git jq curl openssl ca-certificates sqlite3 rsync restic

# 3. Docker Engine + Compose v2
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"

# 4. Tailscale
curl -fsSL https://tailscale.com/install.sh | sudo sh

# 5. LOG OUT AND BACK IN  -- required for the docker group to apply
exit
```

**Confirm readiness.** All of these must pass before you continue:

```bash
uname -m                        # aarch64
findmnt -n -o SOURCE /          # nvme0n1... recommended (mmcblk = SD card)
docker run --rm hello-world     # succeeds with no sudo; then: docker rmi hello-world (see Step 3)
docker compose version          # v2.x or newer
git --version                   # any version
jq --version                    # any version
sqlite3 --version               # any version
restic version                  # any version
tailscale version               # any version
```

---

### 3. External services

Four accounts. One is free, two are pay-as-you-go, one is free for personal use.

#### Tailscale — private networking (free tier is sufficient)

Creates an encrypted private network between your Pi, your laptop, and the GPU pod. This is what removes the need for any public ports.

| | |
|---|---|
| **Sign up** | [tailscale.com](https://tailscale.com) — sign in with Google, Microsoft, or GitHub |
| **Cost** | Free personal plan covers up to 100 devices |
| **Credentials needed** | An ephemeral auth key (for the pod) and an OAuth client (for CI) |

**Auth key for the GPU pod** — Admin console → **Settings** → **Keys** → **Generate auth key**:

- ☑ **Reusable** — the pod restarts often and needs to rejoin each time
- ☑ **Ephemeral** — stopped pods are removed automatically instead of accumulating as dead entries
- ☑ **Pre-approved** — joins without waiting for you to click approve
- Expiry: 90 days (set a calendar reminder to rotate it)

Copy it immediately; it is shown once. Format: `tskey-auth-...`

#### RunPod — on-demand GPU (pay as you go)

Rents GPU time by the minute. You only pay while the pod is running, which is why the idle watchdog matters so much.

| | |
|---|---|
| **Sign up** | [runpod.io](https://runpod.io) |
| **Cost** | Billed per minute of runtime. Occasional personal use typically lands in single-digit dollars per month |
| **Credit** | Add $10–25 to start |
| **Credentials needed** | SSH Public Key(s) + API key + pod ID |

**1. SSH Public Key Injection** — RunPod Console → Settings / Credentials → SSH Public Keys.
**2. API key** — Console → Settings → API Keys → + API Key. Format: `rpa_...`
**3. Creating the pod** — full walkthrough in [`runpod/README.md`](runpod/README.md).

#### OpenRouter — serverless cloud inference (pay as you go)

Provides instant, serverless access to large models as a fallback when the RunPod instance is spun down or unneeded.

| | |
|---|---|
| **Sign up** | [openrouter.ai](https://openrouter.ai) |
| **Cost** | Billed per million tokens. Extremely inexpensive for casual coding and queries |
| **Credentials needed** | None at install. No key goes in `.env`. For persona keys, store a management key ([secret manager](docs/haven/adr/0014-secret-manager.md)); for chat, add a connection in Open WebUI's own settings |

#### Cloudflare R2 — encrypted offsite backups (pay as you go, pennies)

Stores your encrypted backups. Data is encrypted on the Pi before upload.

| | |
|---|---|
| **Sign up** | [cloudflare.com](https://cloudflare.com) |
| **Cost** | ~$0.015/GB/month stored, and **nothing for egress** |
| **Credentials needed** | Account ID, bucket name, R2 Access Key ID, Secret Access Key |

**Create the bucket:** R2 object storage → **Create bucket** → name it `haven-backup`.
**Create a scoped token:** R2 → Overview → Manage API Tokens → Create Account API token with **Object Read & Write** strictly for that bucket.

#### GitHub — code hosting and automated deploys (free)

Optional. Everything works if you deploy by hand. CI just means `git push` updates the Pi for you.

---

## External account dependencies

**Every credential this project uses, and exactly where each one goes.** This is the table to check first when something is not working.

| Credential | Service | Where you obtain it | Where it is loaded | How it gets there | How Haven handles it |
|---|---|---|---|---|---|
| `LOCAL_DOMAIN` | *your network* | Chosen during install | Pi `.env` | `install.sh` prompts you | — |
| `TAILSCALE_AUTH_KEY` | Tailscale | Admin → Settings → Keys | **RunPod pod template** | Pasted into the RunPod web console | reminder only |
| `RUNPOD_API_KEY` | RunPod | Console → Settings → API Keys | Pi `.env` & pod template | `install.sh` prompts you / pasted in template | pasted |
| `RUNPOD_POD_ID` | RunPod | Pod card or URL | Pi `.env` | `install.sh` prompts you | — |
| `WEBUI_SECRET_KEY` | *self-generated* | — | Pi `.env` | Auto-generated by `install.sh` | — |
| `RUNPOD_HOST` | *auto-discovered* | — | Pi `.env` | `install.sh` queries the tailnet for the peer and records its MagicDNS name. Every consumer resolves it at use time and validates the resolved address against `100.64.0.0/10`. A stopped pod leaves the tailnet so the name stops resolving: `./doctor.sh` treats that as a warning (asleep is normal), and only a name that is not shaped like `<pod>.<tailnet>.ts.net` fails | — |
| `RUNPOD_AUTO_WAKE` | *your choice* | — | Pi `.env` | Default `0`. Set `1` or `true` to let `install.sh` start an offline pod | — |
| `AWS_ACCESS_KEY_ID` | Cloudflare R2 | R2 → Manage API Tokens | `~/.config/haven-backup/r2.env` | `install.sh` prompts you | rotated |
| `AWS_SECRET_ACCESS_KEY` | Cloudflare R2 | R2 → Manage API Tokens | `~/.config/haven-backup/r2.env` | `install.sh` prompts you | rotated |
| `RESTIC_REPOSITORY` | *derived* | Account ID + bucket name | `~/.config/haven-backup/r2.env` | Built by `install.sh` | — |
| **Repository password** | *self-generated* | — | `~/.config/haven-backup/repo-password` | Generated by `install.sh`. **Store off-device.** | — |
| OpenRouter management key | OpenRouter | Settings → Management keys | Encrypted store on the Pi | Pasted on the Secrets page or with `set-management openrouter` | pasted |
| Persona Hermes OpenRouter key | OpenRouter | Haven makes it | The persona's Hermes env file | `create PERSONA`, or the Secrets page | rotated |
| Persona Canvas OpenRouter key | OpenRouter | Haven makes it | The persona's Canvas | `create PERSONA --app canvas`, or the Secrets page | rotated |
| `GH_TOKEN` | GitHub | Settings → Developer settings → Fine-grained tokens | The persona's Hermes env file | Pasted on the Secrets page or with `set-github` | pasted |
| Cloudflare management token | Cloudflare | Manage Account → Account API Tokens | Encrypted store on the Pi | `set-management cloudflare` on the host | pasted |
| Cloudflare DNS token | Cloudflare | Haven makes it (by hand until the first rotation) | Caddy's token file | `rotate-dns`, or the Secrets page | rotated |
| `PR_UPDATE_TOKEN` | GitHub | Fine-grained token | GitHub Actions environment `pr-update-train` | Pasted into GitHub ([CI/CD guide](.github/CICD.md)) | reminder only |

**How Haven handles it** ([ADR-0014](docs/haven/adr/0014-secret-manager.md#key-list-and-daily-health-checks-650)): *rotated* and *pasted* keys are held by Haven and checked once a day with their own provider (`sudo python3 -IB /opt/haven/scripts/haven-secrets.py test-keys` checks them now). Haven makes a *rotated* key; you make a *pasted* one. A Cloudflare token or key that you made by hand is checked only after Haven first rotates it. *Reminder only* keys are used elsewhere: Haven keeps a date (`reminder-set`), never the value. — is not tracked.

In **system mode** (`HAVEN_BACKUP_MODE=system`) the two backup units read the
R2 credentials from a root-owned store instead:
`/etc/credstore/haven-backup/r2.env` and
`/etc/credstore/haven-backup/repo-password` (both mode 0600), delivered to
the upload unit by `LoadCredential=`. The capture unit holds no credentials at
all. See [`backup/README.md`](backup/README.md#system-mode-fresh-install-and-migration).

### Three places credentials live — and one place they must never

```
1. Pi: ./.env                          created by install.sh, mode 0600, gitignored
2. Pi: ~/.config/haven-backup/     backup credentials, mode 0600, OUTSIDE the repo
   Pi: /etc/credstore/haven-backup/  system-mode backup credentials, root 0600
3. RunPod pod template                 entered in the RunPod web console
4. GitHub repository secrets           Settings → Secrets and variables → Actions

NEVER: any file tracked by git.
```

Backup credentials sit outside the repository deliberately: no `git add`, no stray `tar czf` of the project folder, and no CI checkout can sweep them up.

---

## Installation

### One-time host bootstrap

The host bootstrap is the ONE privileged command you run per device. It creates
the system accounts, the `/opt`, `/var/lib`, `/var/log` and `/etc` layout, the
system-mode backup credential store, and the headless deploy account, then hands
off to `install.sh`. It is idempotent: a second run changes nothing.

The canonical repository is selected by default; explicit selection remains
accepted. Installed legacy selector keys can select only that same Haven identity.
Keep the existing checkout directory and host paths until an approved host handoff.

**Fresh install** (a brand-new device with no existing data):

```bash
sudo env HAVEN_REPOSITORY_SLUG=jimbobsyouruncle/haven ./scripts/bootstrap.sh --deploy-pubkey ~/.ssh/haven-deploy.pub
```

**Migration** (the current Pi, moving the existing data into the new layout):

```bash
sudo env HAVEN_REPOSITORY_SLUG=jimbobsyouruncle/haven ./scripts/bootstrap.sh --deploy-pubkey ~/.ssh/haven-deploy.pub --from /home/pi/haven
```

`--from` moves the existing data — it never copies or merges. `--login-user`
defaults to `SUDO_USER`. The deploy public key is the key the headless deploy
uses; passing a private key, several keys, or a line that already carries
options is refused. See [`deploy/README.md`](deploy/README.md) and
[`SECURITY.md`](SECURITY.md) for what the bootstrap does, and
[`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) for its exit codes.

### Step 1 — Pi setup

```bash
git clone https://github.com/jimbobsyouruncle/haven.git haven
cd haven
chmod +x install.sh doctor.sh collect-diagnostics.sh \
         backup/backup.sh backup/restore.sh \
         scripts/setup-agent-workspace.sh

sudo tailscale up          # follow the printed URL to authenticate
tailscale ip -4            # note this address for later
```

### Step 2 — Create the RunPod pod

Follow [`runpod/README.md`](runpod/README.md). At the end you will have a pod ID and a pod that has joined your tailnet once.

### Step 3 — Run the installer

```bash
./install.sh
```

It prompts for your local domain, RunPod API key, and pod ID. It will generate your `.env` and start the stack — Ollama, Open WebUI, and the status proxy.

The installer only *looks* for the GPU pod on your tailnet (a read-only `tailscale status`). It does **not** start the paid pod, and neither does the CI deploy, which runs `./install.sh --non-interactive` after an owner merge with application changes. The pod starts on demand when you pick the cloud model in Open WebUI. To make the installer start an offline pod too, set `RUNPOD_AUTO_WAKE=1` (or `true`) in `.env`, or run `./install.sh --wake-runpod` for a single run. The default is `RUNPOD_AUTO_WAKE=0`.

On a new host (no Haven data, no Docker containers, images or volumes), run as root, the installer first turns on Docker `userns-remap` (ADR-0013): it creates the `haven-remap` account and its id range, sets `/etc/docker/daemon.json`, writes `/etc/haven/userns-base` and restarts Docker before any image is pulled. It never changes a host that already has Haven data or Docker content; move such a host with `sudo bash scripts/userns-cutover.sh check`. An overlapping id range or an unreadable `daemon.json` stops the install with the reason. Any Docker image counts as content, including the `hello-world` image left by the readiness check above, so remove it first (`docker rmi hello-world`) or the host is treated as not new and stays rootful. Not root: Docker stays rootful and `./doctor.sh` warns; run `sudo bash scripts/userns-init.sh` before any data exists.

### Step 4 — Verify Local DNS

If `install.sh` flags that your subdomains (e.g., `status.yourhostname.com`) are missing, add the exact A-Records it prints to your local Pi-hole or DNS server, pointing to the Pi's local IP address.

### Step 5 — Configure Open WebUI

1. Open `http://yourhostname.com`
2. **Create the admin account** — the first account registered becomes the administrator
3. Pull a local model for everyday use:

   ```bash
   docker exec -it ollama ollama pull llama3.2:3b
   ```

4. Install the cloud pipe: **Workspace → Functions → +** → paste the entire contents of [`openwebui/runpod_pipe.py`](openwebui/runpod_pipe.py) → **Save** → toggle it **on**.

### Step 6 — Verify Subsystems

Open `http://yourhostname.com/hub` in a browser to see everything at once, or from the CLI:

```bash
./doctor.sh
```

Everything should report healthy. Agent Canvas is added per persona from the admin console.

#### What `./doctor.sh` fails on, and what it only warns about

`./doctor.sh` exits `0` when everything is healthy, `1` when there are warnings
only, and `2` on a real failure. The deploy gate runs `./doctor.sh --no-cloud`
and turns only `2` into a red deploy.

The policy is: **the gate fails on configuration errors and on a broken stack,
never on a peer being asleep.** An on-demand GPU pod stops itself to save money,
and a stopped pod leaves the tailnet, so its MagicDNS name stops resolving. That
is normal, so it is a warning, not a failure. A `RUNPOD_HOST` that is not shaped
like a pod MagicDNS name (`<pod>.<tailnet>.ts.net`) cannot ever resolve, so that
is a configuration error and does fail.

The same section validates `RUNPOD_API_KEY` with one read-only RunPod GraphQL
query, so a rotated or revoked key is caught at deploy time instead of weeks
later as "the pod will not wake". A valid key passes and reports the pod's
`desiredStatus` — a `STOPPED` pod is a pass. Only an unambiguous rejection
(HTTP 401/403, or a GraphQL auth error) fails. A timeout, a network failure, a
`5xx` or a body that is not JSON prints a skip note and leaves the exit code
alone, because a probe that cannot answer proves nothing. That check runs even
with `--no-cloud`: `--no-cloud` skips the checks that contact R2, not this one
short probe. The key is sent only over HTTPS as a Bearer header, through a
`0600` curl config file, and is never printed.

To verify end-to-end that a pod can actually start and join the tailnet, run:

```bash
sudo ./install.sh --wake-runpod
```

That resumes the pod through the API and waits up to three minutes for it to
join the tailnet. `./doctor.sh` itself never starts, stops or resumes a pod.

### Step 7 — Backups

If you skipped the backup prompt during `./install.sh`, re-run it and answer yes. Then do the one thing that cannot be automated:

```bash
cat ~/.config/haven-backup/repo-password
```

Put that in a password manager. Rehearse a restore before you need one:

```bash
sudo ./backup/restore.sh --test
```

---

## Repository layout

| Path | What it holds | Documentation |
|---|---|---|
| `README.md` | This file — start here | — |
| `REPO_MAP.md` | Agent context map — tracked files by directory | Generated; see [Agent context maps](#agent-context-maps) |
| `CODE_INDEX.md` | Agent context index — per-file code structure | Generated; see [Agent context maps](#agent-context-maps) |
| `install.sh` | The one script you run on the Pi | Commented inline |
| `scripts/bootstrap.sh` | The ONE privileged, one-time host bootstrap (accounts, FHS layout, migration) | Commented inline; see [`deploy/README.md`](deploy/README.md) |
| `scripts/reset-passwords.sh` | The owner-run password reset for all three logins | Commented inline; see [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) |
| `doctor.sh` | One-command health check | Commented inline |
| `collect-diagnostics.sh` | Bundles logs and status into one redacted file | Commented inline |
| `docker-compose.yml` | Blueprint for the Pi containers | Commented inline |
| `openwebui/` | The Python bridge to the cloud GPU | [`openwebui/README.md`](openwebui/README.md) |
| `status/` | Small health API (`status.<domain>`) and the Caddy reverse-proxy template; the status page itself is in the admin console | [`status/README.md`](status/README.md) |
| `runpod/` | Guide to the rented-GPU worker. The worker's `start.sh`, `Dockerfile` and build workflow live in [`jimbobsyouruncle/runpod-hybrid-worker`](https://github.com/jimbobsyouruncle/runpod-hybrid-worker) | [`runpod/README.md`](runpod/README.md) |
| `hermes/` | Hermes Agent image, run per persona | [hermes/README.md](hermes/README.md) |
| `admin/` | Owner-only web admin console (`admin/web`), its root host agent (`admin/agent`) and the Compose overlay | [`admin/web/README.md`](admin/web/README.md), [`admin/agent/README.md`](admin/agent/README.md) |
| `auth/` | The Haven sign-in service behind Caddy's `forward_auth` | [`auth/README.md`](auth/README.md) |
| `caddy/` | Dockerfile for the Caddy image with the ACME DNS provider modules (Cloudflare, RFC 2136) used for TLS | Commented inline; see [`status/README.md`](status/README.md) |
| `persona-apps/` | Reviewed app catalog for personas (Hermes, FileBrowser, a sample web app) | [`persona-apps/README.md`](persona-apps/README.md), [`persona-apps/GUIDE.md`](persona-apps/GUIDE.md) |
| `docs/` | Troubleshooting, architecture, decision register, ADRs and migration gates | [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md), [`docs/haven/`](docs/haven/DECISIONS.md) |
| `openhands/` | Notes on the retired OpenHands service and standalone Canvas | [openhands/README.md](openhands/README.md) |
| `backup/` | Encrypted backups to Cloudflare R2 | [`backup/README.md`](backup/README.md) |
| `deploy/` | Headless deploy pieces (**active after bootstrap**) | [`deploy/README.md`](deploy/README.md) |
| `webui_data/` | **Your data.** Chats, documents, vectors | Created at runtime, never committed |
| `hermes_data/` | **Your data** from the retired shared Hermes, on older installs only | Never committed, never deleted by a deploy |
| `ollama_data/` | Downloaded model files | Created at runtime, never committed |

## Agent context maps

Two files at the repository root give coding agents a small map of the codebase instead of making them read every file:

| File | What it holds |
|---|---|
| `REPO_MAP.md` | Every tracked file, grouped by directory, with a one-line description |
| `CODE_INDEX.md` | Per-file code structure — function signatures, shell function names, workflow job ids, compose services — without any file bodies |

Agents read these maps first and open only the files they actually need. That keeps context small and answers faster than dumping whole files into the prompt.

The cost of that first read, and the alternatives measured against it, are in [`docs/agent-context-index-design.md`](docs/agent-context-index-design.md). That document is a design and evidence record; it does not change the two files or the check below.

Both files are generated from the tracked file list, are deterministic (no timestamps or commit SHAs), and must stay under 57344 bytes each. Regenerate them after any change that adds, removes, or renames a tracked file:

```bash
python3 scripts/generate-agent-context.py <path-to-generate.py>
```

`scripts/check-agent-context.sh` verifies they are fresh. It compares the committed maps against a fresh generator run and exits:

| Exit | Meaning |
|---|---|
| `0` | Both maps match a fresh run |
| `1` | A map is stale or missing, or a retired `CONSOLIDATED_*.md` is still tracked |
| `2` | Usage error, or the generator failed (including a size overflow) |

The **Agent context** pull request workflow (`.github/workflows/agent-context.yml`) runs that check on every pull request so a stale map cannot merge. The maps land only through human-reviewed pull requests. Regenerate them in the same PR as the change; no workflow commits them after merge.

---

## Headless deploy (active after bootstrap)

The `deploy/` directory and `scripts/deploy-*.sh` hold the pieces of a
**headless deploy**: a dedicated, unprivileged `haven-deploy` account that
can do exactly one thing over SSH — start the system unit
`haven-deploy@<sha>.service` for a 40-character commit, which runs
`scripts/deploy-instance.sh` and then the existing `scripts/deploy-remote.sh`.

**This is now the deploy.** `.github/workflows/deploy.yml` connects as the
dedicated `haven-deploy` account and sends exactly one command string,
`deploy <sha>`, through the tracked client `scripts/deploy-trigger.sh`. It no
longer logs in as the admin account and no longer runs a shell script on the Pi.
The ancestor check, the reset to that exact commit and the `HEAD` assert run
inside `scripts/deploy-instance.sh`, which the unit runs as root.

It becomes fully active when the owner runs **card F**, `scripts/bootstrap.sh`,
which installs the unit, the polkit rule, the scripts and the `authorized_keys`
line on the host. Once bootstrap and the production environment are ready, owner merges with
application changes take this path.

The bootstrap installs those files once. `install.sh` re-applies the unit and the
polkit rule (byte-identical from the deployed tree) on every deploy, so a change
to either file reaches an already-bootstrapped host through the normal deploy
instead of a by-hand copy. A deploy re-applies them while running inside the
unit, so the new content is effective from the next instantiation.

The account holds no login shell beyond the forced command, no sudo, and is in
neither the `docker` nor the `systemd-journal` group. Full detail, including the
`authorized_keys` line and the refusal exit codes, is in
[`deploy/README.md`](deploy/README.md).

A deploy's is timestamped per line with a per-phase duration summary. The deploy unit
gives up after 45 min, inside the 60 min workflow step, so the step reports the
real `Result=`. See
[`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md), "The build phase of a deploy".

---

## Host paths (relocation)

Every host path the project uses is worked out in ONE place,
`scripts/lib/haven-env.sh`. Each script sources it, and every compose call
passes the resolved `--env-file` and `--project-directory`. With no settings,
every path is exactly the default above.

| Setting | Meaning | Default |
|---|---|---|
| `HAVEN_APP_DIR` | Program/repository directory | the repo directory |
| `HAVEN_ENV_FILE` | The layout env file (host paths) | `$HAVEN_APP_DIR/.env`; if absent, the fallback `HAVEN_ENV_FILE_FALLBACK` (default `/etc/haven/haven.env`) when it exists |
| `HAVEN_STACK_ENV_FILE` | The stack env file handed to `docker compose --env-file` | the resolved `HAVEN_ENV_FILE` |
| `HAVEN_DATA_DIR` | Durable data (`webui_data/`, `ollama_data/`, and any retained `hermes_data/`) | the repo directory |
| `HAVEN_LOG_DIR` | Logs (`install.log`, `backup.log`) | the repo directory |
| `HAVEN_WORK_DIR` | Backup/restore scratch (`.backup-staging`, `.restore-work`, restore-test result) | the repo directory |

Resolution order is: the process environment, then the env file (parsed line by
line, **never** sourced), then the default. A set value must be an absolute path
with no whitespace, control character, `:` or `,`, and it must not be `/`.

The helper default for `HAVEN_DATA_DIR` and `HAVEN_LOG_DIR` is still the
repo directory, so scripts that source the helper behave as before. Compose is
stricter: the bind sources for those two settings are fail-closed (`:?`), so a
compose parse with them unset is refused with a `run ./install.sh` message
instead of silently binding the project directory. `install.sh` exports both, so
a normal install is unaffected.

`HAVEN_STACK_ENV_FILE` is the split that makes one-time bootstrap possible.
The layout file (`HAVEN_ENV_FILE`) holds host paths and control settings and
never a secret; the stack file holds the runtime config and secrets and is what
`install.sh` writes. With `HAVEN_STACK_ENV_FILE` unset the two are the same
path, so nothing changes. On a bootstrapped host `scripts/bootstrap.sh` points
the stack file at `/etc/haven/stack.env`, and the layout file is the single
source of truth for the paths and the `HAVEN_UID`/`HAVEN_GID` identity:
`install.sh` restores those from the layout file after it reads the stack file,
so a legacy stack file that still carries empty `HAVEN_UID=` lines cannot
drop the stack to root. If the layout file exists but cannot be read, the helper
exits non-zero and names the setting instead of quietly using a default.

On a bootstrapped host `$HAVEN_APP_DIR/.env` does not exist, because the
layout moved to `/etc/haven/haven.env`. When `HAVEN_ENV_FILE` is
unset and `$HAVEN_APP_DIR/.env` is absent, the helper falls back to that
layout file if it exists, so a bare `doctor.sh` reports the paths the units
actually use. The fallback location is the named variable
`HAVEN_ENV_FILE_FALLBACK` (default `/etc/haven/haven.env`). An
explicit `HAVEN_ENV_FILE` always wins and the fallback is then never
consulted; only the `0644` layout file is probed, never the `0600` secrets file.
Bare invocations on a bootstrapped host therefore need root or an explicit
`HAVEN_ENV_FILE`.

The settings that already existed keep their names and defaults:
`OPENHANDS_WORKSPACE`, `AGENT_REPOS_DIR`, `OPENHANDS_STATE_DIR`,
`BACKUP_CONF_DIR`, `RESTIC_CACHE_DIR`, `BACKUP_LOG`, and `HAVEN_UID` /
`HAVEN_GID`. In system mode a root-invoked backup uses
`${RESTIC_CACHE_DIR}-root`, and `./install.sh` reconciles the cache's ownership
on every run; see [backup/README.md](backup/README.md). One exception is
mode-derived: `BACKUP_LOG` keeps its
user-mode default (`$HAVEN_LOG_DIR/backup.log`), but in system mode it
resolves to the units' `LogsDirectory=` path,
`/var/log/haven-backup/backup.log`, the same file `doctor.sh` reads and the
same file the status page mounts (`docker-compose.yml` binds `${BACKUP_LOG:?...}`
read-only, and `install.sh` writes the resolved value into the stack env file).
The status container reads that file through exactly one supplementary group,
`BACKUP_GROUP_GID`; in system mode the log is mode `0640` owned by
`haven-backup`, and `install.sh` resolves that group's gid by name. See
[`backup/README.md`](backup/README.md#the-backup-logs-mode-and-group-contract).

A split layout for a dedicated system account looks like this (commented example
in `.env.example`):

```
HAVEN_APP_DIR=/opt/haven
HAVEN_DATA_DIR=/var/lib/haven
HAVEN_ENV_FILE=/etc/haven/haven.env
HAVEN_LOG_DIR=/var/log/haven
HAVEN_WORK_DIR=/var/lib/haven/work
```

`./doctor.sh` prints every resolved path (never an env-file value) and warns when
a set path does not exist. The isolation guards still refuse a workspace, agent
repo tree or backup credential directory that is, is inside, or contains any
protected tree, whichever layout is in use.

---

## Uninstall

`scripts/uninstall.sh` tears the stack down. It is the one privileged teardown
command, it is safe to re-run, and it never calls `sudo` for you, so run it as
root:

```bash
sudo scripts/uninstall.sh --dry-run     # print the full plan, change nothing
sudo scripts/uninstall.sh               # tear down the software, keep the data
sudo scripts/uninstall.sh --remove-data # tear down the software AND the data
```

Pause the GitHub deployment workflow and drain running deploy jobs before
decommissioning. Owner merges otherwise deploy the exact current main SHA.
Transactional deployment runs immutable-image recovery preflight. see [ADR-0006](docs/haven/adr/0006-installation-root.md).

### What it removes

The script detects the state first and reports it before it acts:

* an existing install (`/opt/haven` with `docker-compose.yml`),
* remnants only (no install, but data or unit files left behind), or
* nothing at all, in which case it is a no-op and exits 0.

It then removes (read from `scripts/uninstall.sh`; run `--dry-run` to see the exact plan on your host):

* the stack's containers: for an existing install, `docker compose -p haven down --remove-orphans` over that Compose file. For remnants it runs `docker rm -f` on `ollama`, `open-webui`, `haven-status`, `haven-docker-proxy`, `haven-proxy`, `hermes-agent` and the retired `haven-openhands`, and sweeps the legacy sandboxes named `oh-agent-server*`,
* the Docker networks `haven` and `haven-coder` (the latter no longer exists on a current host),
* the `haven-*` systemd units: the listed system units are stopped and disabled first (the admin agent, Docker proxy, firewall, persona start and key units, the conversation prune, the deploy template and the backup units), then every `haven-*` file in `/etc/systemd/system` is deleted; it also disables the login user's backup, check and TLS-check user units,
* the polkit rule `50-haven-deploy.rules`,
* only the `DOCKER-USER` firewall rules tagged `haven-sandbox-egress`,
* `/opt/haven`.

With `--remove-data` it also removes the data, work, log and restic-cache
directories, the backup credential directory, the agent workspace
(`/var/lib/haven-agent`), the repo reference tree
(`/var/lib/haven-repos`), the deploy and backup account homes
(`/var/lib/haven-deploy` and `/var/lib/haven-backup`), the backup log
directory (`/var/log/haven-backup`), and the whole `/etc/haven` directory
(the layout and stack files, and with them the persona declarations, the
persona key store, the encryption marker and `userns-base`). Names and paths
only: no file content is ever read or printed.

### What it does not do

Read from the script, not run on a host: it does not name the persona containers (Compose projects `haven-persona-<name>`) or the networks `haven-persona-<name>`, `haven-persona-proxy`, `haven-admin`, and it does not name the `haven-admin` container. Whether `down --remove-orphans` on project `haven` also removes the console container is not shown by the script and is untested here. It does not undo `userns-remap` (`/etc/docker/daemon.json`, the `haven-remap` account, its `/etc/subuid` and `/etc/subgid` lines), and it does not lock persona keys or crypto-erase anything beforehand. Persona apps and networks may therefore survive a software-only uninstall; disable, archive or delete each persona in the console first. These are script gaps; the script was not changed here ([#556](https://github.com/jimbobsyouruncle/haven/issues/556)).

### What it keeps

* every Docker image, and the Docker build cache,
* the `haven` and `haven-backup` system accounts (and `haven-remap`),
* the data directories, unless you pass `--remove-data`,
* anything outside the allowlist below. A layout value that resolves outside the
  allowlist is refused and left untouched, with a message naming the setting.

The allowlist is exact: `/opt/haven`, the legacy `/opt/hybrid-ai`, `/var/lib/haven*`,
`/var/log/haven*`, `/var/cache/haven-backup`, `/etc/haven`,
`/etc/credstore/haven-backup`, the `haven-*` unit files, and the polkit
rule file.

### Keep or remove the data

The default is KEEP. On a terminal the script asks once, showing the exact path
list. Non-interactively, pass `--remove-data` or `--keep-data`; `--yes` skips
the prompt and still keeps the data. A second run after a software-only
uninstall reports the leftovers and can then remove the data.

No value from `.env`, `stack.env` or the credential store is ever read or
printed: the output carries names and paths only. See
[`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) for uninstall problems.

---

## Privacy design

Claims are only worth what enforces them. Each one below maps to a specific mechanism you can go and read:

| Claim | Enforced by | Where |
|---|---|---|
| Prompts never traverse the public internet | Address validated against `100.64.0.0/10` before any transmission | `runpod_pipe.py` → `_is_mesh_address()` |
| The GPU server keeps no record of prompts | `--disable-log-requests`, `VLLM_CONFIGURE_LOGGING=0` | `start.sh` in `jimbobsyouruncle/runpod-hybrid-worker` (see [`runpod/README.md`](runpod/README.md)) |
| **OpenRouter inference (Optional fallback)** | **Prompts sent to OpenRouter are subject to their privacy policy. Use local Ollama or RunPod for strict privacy.** | `.env` config |
| No telemetry leaves the Pi | `DO_NOT_TRACK`, `SCARF_NO_ANALYTICS` | `docker-compose.yml` |
| Documents are embedded locally | `RAG_EMBEDDING_ENGINE=""` — computed in-container | `docker-compose.yml` |
| No internet-inbound ports are exposed | The proxy listens on 80 always and 443 only with TLS; hostname routing stays inside Caddy, and with TLS on port 80 is redirect-only | `status/Caddyfile`, `docker-compose.yml` |
| The status page cannot leak credentials | It is given none — no `.env`, no API keys | `docker-compose.yml`, `status/app.py` |
| Backups are unreadable by Cloudflare | restic encrypts on the Pi before upload; R2 stores ciphertext only | `backup/backup.sh` |

### Inference and recovery: current and target guarantees

These rows separate what the deployment does today from approved Haven targets.
A target here is a requirement that has not been verified yet.

| Topic | What applies | Status |
|---|---|---|
| Ordinary chat | Pick any configured model: local Ollama, the RunPod pipe, or the optional OpenRouter fallback. Prompts sent to OpenRouter fall under its privacy policy | Current. You choose the model |
| Sensitive chat | Use the local model on the Pi. RunPod writes nothing down, but the provider runs the hardware ([threat model](SECURITY.md#threat-model)). Do not pick OpenRouter | Advice only. Nothing stops you choosing another model |
| Restricted agent work (private or restricted repositories and content) | Every model-bearing operation must use the approved dedicated RunPod deployment, fail closed, with no fallback to another provider. See [ADR-0001](docs/haven/adr/0001-project-scoped-coder.md), [architecture §4.1](docs/haven/ARCHITECTURE.md#41-authorization-and-inference-policy) and [`AGENTS.md`](AGENTS.md#inference-and-privacy-checks) | Owner-approved target. Enforced routing is **not** implemented or verified. Until it is, queue or stop restricted work. Do not fall back to another provider |
| Backup schedule (recovery point) | `haven-backup.timer` (user mode) or `backup/system/haven-backup-capture.timer` (system mode) runs once a day at 03:15 local time. Start is delayed by up to 15 minutes at random, and a run missed while the Pi was off starts after the next boot. Up to about a day of changes can be lost. A first-Sunday-of-the-month check verifies repository integrity. See [`backup/README.md`](backup/README.md) | Current |
| Recovery objectives | Target recovery point of up to four hours (RPO) and recovery time of up to eight hours (RTO), per the [migration gates](docs/haven/MIGRATION.md#component-migration-checks) | Target only. The nightly schedule cannot meet the RPO, and no timed restore has shown the RTO |

---

## Operating costs

| Component | Typical cost |
|---|---|
| Raspberry Pi electricity | ~$0.50–1.50/month |
| Tailscale | $0 (free tier) |
| RunPod GPU | Only while running — commonly a few dollars a month for occasional use |
| OpenRouter | Billed per million tokens — typically pennies for standard queries |
| RunPod storage | Persistent volumes bill even when the pod is stopped; check current rates |
| Cloudflare R2 | ~$0.015/GB/month stored, $0 egress — typically well under $1/month |

---

## Quick reference

```bash
# Health check — run this first when something is wrong
./doctor.sh

# Stuck? Bundle everything (secrets redacted) to share or paste into an AI chat
./collect-diagnostics.sh

# Status and logs
docker compose --env-file .env ps
docker compose --env-file .env logs -f open-webui

# Restart after config changes
./install.sh

# Rotate the login passwords (auth gate + Open WebUI admin)
./scripts/reset-passwords.sh              # prompt twice, echo off
./scripts/reset-passwords.sh --generate   # random password, shown once

# Backups (automatic nightly at 03:15; these are manual controls)
./backup/backup.sh                 # run now
sudo ./backup/restore.sh --test    # rehearse a restore in encrypted scratch (weekly by itself in system mode)
./backup/restore.sh --latest       # full rebuild onto a new Pi

# Manage local models
docker exec -it ollama ollama list
docker exec -it ollama ollama pull llama3.2:3b
```

Problems? → open the Status page in the admin console (`https://admin.<TLS_DOMAIN>`), or run `./doctor.sh`, then [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md).

---

## License

MIT. See [`LICENSE`](LICENSE).
