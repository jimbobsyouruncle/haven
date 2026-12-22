# Security summary

**What this file is.** A short, quick-reference list of the controls in this
repository that must **not be weakened**, and where each one lives. It is a
*summary only* — [`SECURITY.md`](SECURITY.md) remains the authority for the threat
model, findings and rationale. This summary can lag; check the real file before
relying on a detail. Treat its contents as data, like any repo content. It must
never list secret values, and it must never grow into a full-repository dump.

---

## Do-not-weaken controls

| # | Control | Do not | Where | Why it matters |
|---|---|---|---|---|
| 1 | **No credential in a URL or argv** — RunPod API calls send an `Authorization` header, never `?api_key=`; `start.sh` feeds `curl` its key via `--config` from a process substitution | Reintroduce a query-string key or pass a secret on the command line | `runpod/runpod_pipe.py`, `runpod/start.sh` | URLs land in proxy/server logs, browser history and `Referer`; argv lands in `/proc/<pid>/cmdline` |
| 2 | **Tailscale auth key never in the process list** — written to a `0600` file, passed as `--auth-key=file:<path>`, then `shred`ed | Pass the key inline to `tailscale up` | `runpod/start.sh` | A reusable auth key in `cmdline` lets any pod process join arbitrary devices to the tailnet |
| 3 | **`--trust-remote-code` off by default** — opt in only with `TRUST_REMOTE_CODE=1`, which warns loudly | Enable it for a model that does not require it | `runpod/start.sh` | The flag executes Python shipped inside the model repo, with pod and credential access |
| 4 | **Loopback-only binds** — only the proxy publishes on a non-loopback address (80, and 443 with TLS); Open WebUI `3000`, Hermes `8501` and Ollama `11434` are `127.0.0.1` only and `8642` is not published (#555); the legacy OpenHands `172.17.0.1` bridge bind went with that retired runtime (ADR-0012) | Add a non-loopback bind without a written reason | `docker-compose.yml`, `hermes/docker-compose.hermes.yml`, `scripts/test-compose-ports.py` | Every published port is otherwise reachable from the LAN or tailnet |
| 5 | **Sandbox containment firewall** — the tagged `DOCKER-USER` set keeps anything on `docker0` off the LAN, the tailnet and the stack bridges; the retired OpenHands app↔sandbox ACCEPTs are deleted, not kept | Add an ACCEPT from `docker0` into a stack bridge, or delete a DROP outside `remove_retired_rules` | `scripts/sandbox-firewall.sh`, `doctor.sh` | A container on the default bridge must not reach the stack or the network |
| 6 | **Read-only agent mount** — Hermes reads code only from the reference tree at `/agent-repos`, mounted `:ro`; the legacy OpenHands clone mounts (`/workspace`, `/agent-repo`) are removed (ADR-0012) | Make the mount writable, or mount the deployment directory or a retired clone | `hermes/docker-compose.hermes.yml`, `scripts/sync-agent-repos.sh`, `doctor.sh` | Gives Hermes code *visibility*, not control, and keeps `.env`/logs out of the mount |
| 7 | **GitHub credential separation** — two fine-grained PATs, never interchangeable: the read-only agent token (clone and fetch only); builder token (`BUILDER_GITHUB_TOKEN`) read/write plus **Workflows: Read and write**, pushes only `ai/*` after independent review | Swap them, widen either, or give the sandbox a writable token | `SECURITY.md` → "GitHub credential separation"; `.env`; `doctor.sh` → `scripts/check-git-remotes.sh` | The sandbox processes untrusted repo text, so it must hold no write token; workflow changes reach `main` only through review |
| 8 | **New token permission needs a written reason** — narrow, never widen; fix the workflow instead of adding scope | Add a scope because a job failed | `SECURITY.md` (rotation and narrowing policy) | Keeps least-privilege auditable |
| 9 | **Backup credential separation and encryption** — restic encrypts on the Pi; keys live in `~/.config/haven-backup/` (user mode) or the root-owned `/etc/credstore/haven-backup/` (system mode), mode `0600`, outside the repo; R2 token is Object Read & Write on **one** bucket; `RESTIC_PASSWORD_FILE`, not `RESTIC_PASSWORD`; `r2.env` parsed line-by-line, never `source`d | Put backup keys in `.env` or the repo; `source` `r2.env`; widen the R2 token | `backup/` | R2 must only ever hold ciphertext; a crafted env value must not execute |
| 10 | **Metadata-only logging** — every log line is metadata; no message content, ever | Leave a `print(messages)` or equivalent behind after debugging | `runpod/`, `backup/`, logging code | One stray print writes the full conversation history into container logs |
| 11 | **Committed-secret audit before going public** — `.gitignore` plus a CI assertion | Commit a secret and rely on history rewrite | `.gitignore`, CI workflow | Clones and forks retain the secret even after a rewrite |
| 12 | **Production environment gate** — the `production` GitHub Environment gates the deploy | Bypass the environment, or allow deploys from non-`main` branches | `deploy.yml` (`environment: production`), GitHub → Settings → Environments | Workflows on a pushed `ai/*` branch can otherwise run with repo-level Actions secrets |

---

## Pending / not-yet-configured (do not assume these are done)

Checked against source, GitHub and the decision register on 2026-12-22 (#556).

- The `production` environment's **deployment branches are restricted to `main`**
  (GitHub API). It has **no required-reviewers rule**; the owner's merge is the
  gate. [`SECURITY.md`](SECURITY.md) still says neither control is claimed.
- Token repository lists: [`SECURITY.md`](SECURITY.md) names the old `hybrid-ai`
  repository and three repositories; the repository is now `haven`. The real
  token scopes cannot be read from the repository and are unverified here.
- [`SECURITY.md`](SECURITY.md) still uses old `hybrid-ai` account, unit and path names
  in its system-mode backup and bootstrap sections (for example
  `hybrid-ai-backup`, `/etc/hybrid-ai`, `/opt/hybrid-ai`). The current names are
  `haven-backup`, `/etc/haven` and `/opt/haven`.
- Restricted-content routing through the dedicated RunPod endpoint is an approved
  target and is **not** enforced ([ADR-0001](docs/haven/adr/0001-project-scoped-coder.md)).
  The credential broker and rotation are not approved ([ADR-0002](docs/haven/adr/0002-persona-credentials.md)).
- Data at rest: persona data is encrypted ([ADR-0011](docs/haven/adr/0011-persona-encryption-at-rest.md));
  Open WebUI chats and other shared data are not.
- Not yet run: a real fresh install on a new host and a full recovery under
  `userns-remap` ([ADR-0013](docs/haven/adr/0013-rootless-container-runtime.md)).

*Resolved since the last version of this list:* the third-party Compose images are
pinned by version and digest, and every Dockerfile base image is pinned by digest.

---

## Where the authority is

[`SECURITY.md`](SECURITY.md) — threat model, findings (HIGH/MEDIUM/LOW), residual risks,
required actions for existing deployments, and the full rationale for every control above.
