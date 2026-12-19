# openhands/ — natural-language code maintenance

> **Retired ([ADR-0012](../docs/haven/adr/0012-retire-legacy-openhands.md)).** The legacy
> OpenHands service is no longer deployed. This directory is kept for a revert and is removed
> in a later step; its data stays on the host until a separately approved deletion.

A separate OpenHands service that maintains this project's code. Open WebUI stays the chat
and RAG interface; OpenHands gets a writable repository workspace and an isolated Docker
sandbox for editing and running commands.

| File | Purpose |
|---|---|
| `docker-compose.openhands.yml` | Compose overlay adding the service |
| `AGENTS.md` | Standing instructions the agent must read first |
| `prompts/` | Reusable task templates |
| `scripts/openhands-control.sh` | Start, stop, logs, status, workspace refresh |

---

## The workspace is a separate clone

**This is the most important thing on this page.** OpenHands does *not* work in the
deployment directory. It works in a dedicated clone, by default `~/hybrid-ai-agent`, created
and guarded by `scripts/setup-agent-workspace.sh`.

The reason is not tidiness. OpenHands mounts its workspace read-write and the sandbox runs as
your uid. If the workspace were the deployment directory, the sandbox could read:

- `.env` — your RunPod API key and Open WebUI session key
- `install.log`, `backup.log`

Mode 0600 would not help, because 0600 means "readable by your user" and the sandbox *is*
your user.

That matters because the sandbox is the component that processes **untrusted text** — log
files, diagnostic bundles, issue bodies, repository content. `AGENTS.md` tells the agent to
treat that text as data rather than instructions, but an instruction is a mitigation. A clone
is a boundary.

The secondary benefit is real too: the agent never edits files underneath a running stack.

```text
~/hybrid-ai            deployment. Has .env. Agent cannot see it.
~/hybrid-ai-agent      agent workspace. A clone. No credentials.
```

Your workflow: agent branches and commits in the workspace → you review the diff → you pull
into the deployment directory when satisfied.

`install.sh` sets this up. To do it by hand or verify it:

```bash
./scripts/setup-agent-workspace.sh
./scripts/setup-agent-workspace.sh --check
```

The script refuses to proceed if the workspace is, is inside, or contains any protected tree
— `HAVEN_APP_DIR`, `HAVEN_DATA_DIR`, `HAVEN_LOG_DIR`, `HAVEN_WORK_DIR`, the
directory the env file lives in, the directory the STACK env file
(`HAVEN_STACK_ENV_FILE`) lives in, or `BACKUP_CONF_DIR` — and fails if an env file or log
file is found in the clone. On a bootstrapped host the layout file
(`/etc/hybrid-ai/hybrid-ai.env`) and the stack file (`/etc/hybrid-ai/stack.env`) are two
different files, and BOTH of their directories are guarded. A bare invocation that does not
name the layout file still finds it: when `HAVEN_ENV_FILE` is unset and
`$HAVEN_APP_DIR/.env` is absent, the helper falls back to
`HAVEN_ENV_FILE_FALLBACK` (default `/etc/hybrid-ai/hybrid-ai.env`) when it exists.

On a bootstrapped host the workspace and the repo tree are SIBLINGS of the data dir, never
children of it: `scripts/bootstrap.sh` renders `OPENHANDS_WORKSPACE=/var/lib/hybrid-ai-agent`
and `AGENT_REPOS_DIR=/var/lib/hybrid-ai-repos`, both owned by the `hybrid-ai` account. This
keeps them outside `HAVEN_DATA_DIR` (`/var/lib/hybrid-ai`), which the guards above refuse.
A re-run against a tree an earlier, wrong bootstrap left under `/var/lib/hybrid-ai/agent-*`
moves that child up to its sibling with a same-device rename; if both copies hold data it
refuses with exit `6` before any move.

On every run it also refreshes the existing clone, so the workspace-root copy of
`openhands/AGENTS.md` stays current without a manual pull. The refresh fetches, then
fast-forwards only when the clone is clean and on its default branch. If the tree is dirty, on
another branch, or the fetch fails, it warns and skips rather than resetting or discarding
work. A failed fetch is a warning, so `install.sh` continues.

### Multi-repo jobs: `project/<repo-name>`

The workspace root is a hybrid-ai clone. It holds these instructions, and it is not the target
of a job unless the task says so. When a job names a repository, OpenHands clones that
repository into `project/<repo-name>` inside the workspace
(`${OPENHANDS_WORKSPACE}/project/<repo-name>`). The agent works only in that clone, so a job on
another owned repository never edits the hybrid-ai clone at the root.

```text
~/hybrid-ai-agent                    workspace root. A hybrid-ai clone with AGENTS.md.
~/hybrid-ai-agent/project/<repo>     the job's own clone. This is where work happens.
```

Owned repositories do not all use `main`, so `AGENTS.md` tells the agent to fetch and read the
remote default branch (`git symbolic-ref --short refs/remotes/origin/HEAD`) before branching,
and to branch from `origin/<default>` rather than a local `main` or `master`.

---

## Conversation directories and the quarantine

The workspace is bind-mounted read-write into the sandbox as `/workspace`, so the
agent's conversations live on the host at:

```text
${OPENHANDS_WORKSPACE}/conversations/<conversation-id>/     one directory per conversation
${OPENHANDS_WORKSPACE}/conversations/<conversation-id>/owner_lease.json
```

`owner_lease.json` is the lease that says whether a conversation is still owned by
a running process. Fields observed on a live host: `owner_instance_id`,
`generation`, `expires_at`, `owner_host`, `owner_pid`. `expires_at` carries the
deadline; the sweep reads it as epoch seconds (a value above 1e12 is read as
milliseconds) or as an ISO-8601 string, and an ISO-8601 value without a zone is
read as UTC.

These directories are **invisible to the OpenHands conversation API**: a live host
reported 0 conversations while 29 directories, about 8.3 GB, sat on disk. The app
forgets a conversation long before its directory leaves the workspace, so an
API-driven cleanup cannot see them. `scripts/prune-conversations.sh` therefore
walks the directory tree.

The sweep MOVES; it does not shred. A stale directory is moved to:

```text
<dirname of HAVEN_DATA_DIR>/hybrid-ai-conversation-quarantine/<YYYYMMDD>/<conversation-id>/
```

That root is on the same filesystem as the conversations tree, is created mode
0750 and root-owned, and is asserted to sit outside every tree the backup captures
(`HAVEN_DATA_DIR`, `HAVEN_APP_DIR`, `HAVEN_WORK_DIR`,
`HAVEN_HERMES_DATA_DIR`, `HAVEN_WEBUI_DATA_DIR`, `OPENHANDS_WORKSPACE`).
If it does not, the sweep refuses to move anything. `HAVEN_PRUNE_QUARANTINE_BASE`
overrides the root and is still subject to the same assertion.

The quarantine root is bounded: `<YYYYMMDD>` run directories older than
`HAVEN_PRUNE_QUARANTINE_RETENTION_DAYS` (default `90`) are deleted, only after
the backup assertion passes and only inside that root. An explicitly empty or
`0` value opts out and never deletes.

A directory with no `owner_lease.json` is refused on every run: the fail-safe
keeps an absent lease. `HAVEN_PRUNE_ALLOW_LEASE_LESS` is the default-OFF
opt-in that lets one move once its own mtime is past `HAVEN_PRUNE_AGE_SECONDS`,
and `./doctor.sh` warns with the count when any exist.

Moving a directory back into `conversations/` restores it, because the sweep
moves rather than shreds. Permission to move it is checked before the move: a
symlinked or non-plain-token directory name is refused and never followed, a
directory whose lease is unreadable or unrecognised is refused and never moved —
reported as a refusal, not as kept-live, so an unreadable lease fails closed — a
directory whose lease is missing is refused unless
`HAVEN_PRUNE_ALLOW_LEASE_LESS` is set, and a directory reached by a running
container is skipped. The schedule, the knobs and
the inspection steps are in
[`../docs/TROUBLESHOOTING.md`](../docs/TROUBLESHOOTING.md#the-disk-keeps-filling-with-conversation-directories).

---

## Sandbox git ownership and `/etc/gitconfig`

Git inside the sandbox needs a nudge, and this is why.

The sandbox runs as the image's unprivileged uid (10001). The bind-mounted workspace is owned
by the host account, so the two uids differ. Git compares uids, not permissions, so it refuses
the mount and exits 128 with:

```
fatal: detected dubious ownership in repository at '/workspace/project/...'
```

`sudo git` does not help: git compares the process uid, so root does not bypass the check.
The `SANDBOX_USER_ID` line in the overlay is inert — app-server 1.10.0 and agent-server 1.37.1
never read it.

The fix is a system git config, `openhands/sandbox-gitconfig`, mounted read-only at
`/etc/gitconfig` in every new sandbox. It lists only the two workspace roots:

```ini
[safe]
	directory = /workspace
	directory = /workspace/project/*
```

The blanket `safe.directory = '*'` is deliberately not used: it would mark every repository on
the system trusted, including any untrusted clone. Wildcard matching needs git 2.47 or newer;
the image ships 2.47.3. `install.sh` copies the file into the workspace so the mount source
exists before Docker starts a sandbox.

Verify in a fresh sandbox:

```bash
docker exec <sandbox> git -C /workspace/project/hybrid-ai remote -v   # exits 0
docker exec <sandbox> git -C /workspace/project/hybrid-ai merge-base origin/main HEAD
```

An existing sandbox keeps the mounts it was created with. After changing anything here, re-run
`./install.sh` and start a new conversation.

---

## The clone is also visible to Hermes, read-only

Hermes reads the same clone at `/agent-repo`, mounted read-only
(`${OPENHANDS_WORKSPACE}:/agent-repo:ro`). It is never the deployment directory — the same
script above refuses that — and `:ro` means Hermes can read the code OpenHands is working on
but cannot modify it. Writes to `/agent-repo` fail inside the Hermes container.

Hermes also mounts a second, separate tree read-only at `/agent-repos`
(`${AGENT_REPOS_DIR}:/agent-repos:ro`, default `${HOME}/hybrid-ai-repos`). That tree holds one
read-only clone of every non-fork repository you own, each on its own default branch, and is
built by `scripts/sync-agent-repos.sh`. It is separate from this working clone so Hermes can
read all your code — including agent-context markdown files once they exist — regardless of
which `ai/*` branch OpenHands last left checked out here. See
[`../hermes/README.md`](../hermes/README.md#the-read-only-agent-repo-reference-tree-agent-repos).

OpenHands and Hermes share one dedicated Docker network, `coder-net`, defined in
`docker-compose.yml` with `internal: true`. It has exactly two members — `openhands` and
`hermes` — and no route off the host: no LAN, no internet, no published ports. Hermes uses it
to reach the OpenHands API at `http://openhands:3000` by service name.

This adds no host port bindings. OpenHands keeps its existing `127.0.0.1` bind for the UI and
its `172.17.0.1` bind for sandbox webhooks, both unchanged (see the note in
"Security summary" below).

---

## Access

Loopback only, by design. From your workstation:

```bash
ssh -L 3001:127.0.0.1:3001 <user>@<pi-tailnet-name-or-ip>
```

Then open `http://127.0.0.1:3001`.

There is no Caddy route and there must not be one. The controller mounts the Docker socket to
create sandbox containers, which is effectively host root. An IP allowlist is not a sufficient
control for a service that can execute arbitrary code as root.

---

## First-time setup

1. Run `./install.sh` — it creates the workspace clone and starts the service.
2. Open OpenHands through the SSH tunnel.
3. In **Settings → LLM**, choose a provider and model and enter the credential. It is stored
   in `${OPENHANDS_STATE_DIR}` (default `~/.openhands`), outside the repo and outside the sandbox.
4. Start a conversation with: *"Read `/workspace/openhands/AGENTS.md` and follow it."* The
   file tells the agent to work in the job's own clone under `project/<repo-name>`, so the
   same instruction works for a job on any owned repository, not just hybrid-ai.
5. For a task, paste the relevant file from `prompts/` and add your specifics: `feature.md` for new behaviour, `fix-from-diagnostics.md` for working from a diagnostic bundle, `security-review.md` for a review pass.

---

## Always pass the overlay

```bash
docker compose -f docker-compose.yml \
               -f openhands/docker-compose.openhands.yml \
               --env-file .env <command>
```

The short form works for `logs` and `ps`, which is what makes the exception dangerous:
**`up -d --remove-orphans` without the overlay deletes the OpenHands container**, because
compose treats it as an orphan. `install.sh` uses `--remove-orphans` on every run.

`scripts/openhands-control.sh` always passes both files, the resolved `--env-file`, and
`--project-directory "$HAVEN_APP_DIR"`. Prefer it:

```bash
./openhands/scripts/openhands-control.sh status
./openhands/scripts/openhands-control.sh logs
./openhands/scripts/openhands-control.sh restart
./openhands/scripts/openhands-control.sh update
./openhands/scripts/openhands-control.sh workspace   # refresh the clone
```

State in `${OPENHANDS_STATE_DIR}` (default `~/.openhands`) survives container removal, so recovery is just `start` — but the
surprise is worth avoiding.

---

## Sandbox image repository and tag

The sandbox runs the agent-server image named by two settings in `.env`:
`OPENHANDS_AGENT_IMAGE_REPOSITORY` and `OPENHANDS_AGENT_IMAGE_TAG`. The overlay passes
them to the app server as `AGENT_SERVER_IMAGE_REPOSITORY` and `AGENT_SERVER_IMAGE_TAG`.

The repository value matters because the app server reserves the canonical string
`ghcr.io/openhands/agent-server` for the SDK version bundled inside the app-server
image. When that exact string is set, the app server silently rewrites the tag to its
bundled SDK version and logs a warning. A newer tag such as `1.37.1-python` is then
ignored, so the sandbox keeps running the old SDK. No app-server release bundles an SDK
at or above 1.37, so pinning a newer tag on the canonical repository can never take
effect.

The default here is now the derived hybrid image,
`ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid:1.37.1-python-hybrid.3` (see
[Derived sandbox image](#derived-sandbox-image-shellcheck-semgrep-and-other-tooling) below).
Neither that name nor the CDN alias `docker.openhands.dev/openhands/agent-server` is
the canonical string, so the app server honours `AGENT_SERVER_IMAGE_TAG`. That is what
makes the `1.37.1-python-hybrid.3` pin work.

If you set your own repository or tag, `install.sh` leaves both untouched. It migrates
only the exact stale values on upgrade, and the stock default pair together (see the
cut-over notes below).

---

## Derived sandbox image (shellcheck, semgrep and other tooling)

The deployed base image does not ship `shellcheck` or `semgrep`, so the repository's
own ShellCheck and Semgrep (SAST) gates (`sast-checks.yml`) cannot run inside a
sandbox. An agent handed a failure therefore cannot reproduce or fix it locally. The
derived image closes that gap. It adds, on top of
`docker.openhands.dev/openhands/agent-server:1.37.1-python`:

| Package | Why |
|---|---|
| `shellcheck` | Reproduce the repo's CI ShellCheck gate inside the sandbox |
| `semgrep` | Reproduce the repo's CI Semgrep (SAST) gate inside the sandbox |
| `sqlite3` | Inspect the Open WebUI SQLite database |
| `rsync` | Move files in and out of the agent workspace |
| `restic` | Verify and read the backup repository |

`jq` is already in the base image, so it is not reinstalled.

`shellcheck` is **not** the apt package. The CI gate (`ludeeus/action-shellcheck`
2.0.0, track `stable`) runs ShellCheck **0.11.0**, while apt still ships 0.10.0. The
Dockerfile therefore installs the pinned upstream **0.11.0** static `linux/arm64`
binary to `/usr/local/bin/shellcheck`, verifying its sha256 before install so a
mismatch fails the build. PATH must resolve 0.11.0 to match the gate; fix a future
divergence by raising the image to the gate's version, never by weakening the gate.
`curl` and `xz-utils` are pulled in as the fetch and extract dependencies for that
download and are otherwise benign.

`semgrep` is the pinned **1.179.0** aarch64 wheel installed with the base image's
`python3 -m pip`, matching the gate's `semgrep/semgrep:1.179.0` image. Its sha256 is
verified before install and the build asserts `semgrep --version` reports `1.179.0`,
so a wrong wheel or version fails closed. Rule-drift residual: the gate's
`--config auto` fetches rules remotely from the Semgrep registry and those rules are
**not** version-pinned to the binary, so a green local scan cannot guarantee a green
gate. Locally, `--config auto` also needs metrics/egress; semgrep refuses to run it
with `SEMGREP_SEND_METRICS=off`. CI remains the authority.

The Dockerfile is `openhands/agent-server/Dockerfile`. It installs the packages and
the pinned binary as root in one layer, then ends with `USER openhands`; it sets no
`ENTRYPOINT` and no `CMD`, so the base image's
`tini -- /usr/local/bin/openhands-agent-server` is inherited unchanged and the sandbox
still runs as the unprivileged `openhands` account.

**This image is now the deployed default.** The cut-over has landed:

- `install.sh` (STEP 8 `.env` template and the `docker pull` fallback),
  `.env.example`, and `openhands/docker-compose.openhands.yml` all default
  `OPENHANDS_AGENT_IMAGE_REPOSITORY` to
  `ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid` and
  `OPENHANDS_AGENT_IMAGE_TAG` to `1.37.1-python-hybrid.3`.
- A previously deployed host has the OLD default pair written verbatim in `.env`
  (`docker.openhands.dev/openhands/agent-server` AND `1.37.1-python`). Since
  STEP 8 rewrites `.env` as `${VAR:-default}`, those explicit values would
  survive every deploy, so STEP 2b unsets them. The migration is **pair-exact**:
  it unsets BOTH variables only when BOTH load as the old pair. If the owner
  customised EITHER half, both are preserved and the pin is logged as left
  alone — two independent unsets keyed off the value alone would silently reset
  a custom tag to the new default.
- A host that already cut over carries an earlier hybrid tag verbatim
  (`ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid` AND
  `1.37.1-python-hybrid.1` or `1.37.1-python-hybrid.2`). STEP 2b unsets each
  pair too, so STEP 8 writes the current hybrid.3 default. The hybrid.2 build
  raised the image's ShellCheck to 0.11.0; hybrid.3 adds Semgrep 1.179.0 to
  match the SAST gate. Those branches are pair-exact as well, so a customised
  repository or tag stays put.
- The new repository is **not** an OpenHands-canonical name (only
  `ghcr.io/openhands/agent-server` is), so the app server does not re-pin the
  tag and `1.37.1-python-hybrid.3` should be honoured. That is pending the
  post-merge live check.
- **Rollback:** reverting the merge does NOT revert a deployed host's `.env` —
  the migration already rewrote it. A rollback must re-set the old pin in `.env`
  (or unset both variables) and re-run `install.sh`.

**`./doctor.sh` now detects drift.** A live sandbox was seen running the stock
`docker.openhands.dev/openhands/agent-server:1.33.0-python` (no shellcheck, no
semgrep) even though the stack had defaulted to the hybrid pin since
2026-10-19. Two different faults look identical from the UI, so the
"OpenHands sandbox" section grew a warn-only probe. It resolves the expected
pin from `OPENHANDS_AGENT_IMAGE_REPOSITORY` / `OPENHANDS_AGENT_IMAGE_TAG`
(same defaults as `install.sh`, so the two cannot disagree), then:

1. reads `AGENT_SERVER_IMAGE_REPOSITORY` and `AGENT_SERVER_IMAGE_TAG` from the
   `hybrid-ai-openhands` container and compares the pair with the pin;
2. reads every live `oh-agent-server-*` container's real image with
   `docker inspect -f '{{.Config.Image}}'` and compares it with
   `repository:tag`.

The two warn branches mean different things:

- **`OpenHands app-server does not carry the pinned sandbox image env`** — the
  env never reached the app-server. The host `.env` carries explicit
  `OPENHANDS_AGENT_IMAGE_*` values, which `${VAR:-default}` in `install.sh`
  preserves on every deploy.
- **`<sandbox> runs image <stock>, not the pinned <pin>`** — a sandbox keeps
  the config it was created with, so an env fix never reaches a running one.
  If a **fresh** sandbox is still stock while the app-server carries the
  hybrid pair, then the app-server build does not honour the override. That is
  a finding to report and investigate upstream at the deployed app-server tag
  (or answer with a pin bump) — not something to patch around in this stack.

The probe is warning-only: it calls `warn`/`pass` and a skip note, never
`fail()`, so it can never turn a deploy red. Docker absent, `docker inspect`
failing, or `hybrid-ai-openhands` missing each print a skip note and leave the
exit code untouched.

**Post-merge decision tree:**

| What doctor reports | Meaning | What to do |
|---|---|---|
| app env ≠ hybrid pair | host `.env` carries explicit `OPENHANDS_AGENT_IMAGE_*` | unset them by name, re-run `./install.sh`, start a fresh sandbox |
| app env = hybrid pair, but a fresh sandbox is stock | the app-server build ignores the override | investigate upstream at the deployed app-server tag, or bump the pin |
| app env and every sandbox are hybrid | the earlier stock observation was a stale pre-cutover sandbox | remove stale sandboxes and re-check |

`scripts/test-doctor-sandbox-image.sh` proves all of this offline against a
fixture-driven docker stub, without a daemon or network.

**Publishing is automatic on a merge to `main`.** A push to `main` that changes
`openhands/agent-server/Dockerfile` builds and pushes the image with no human in
the loop. The tag is not supplied by hand: it is read from the `default:` of the
`image_tag` input in `.github/workflows/sandbox-image.yml`, so the same merge that
edits the Dockerfile **must** bump that default. A push-triggered run whose
resolved tag already exists on GHCR fails before building (tag immutability guard)
and names the required bump, so a forgotten bump cannot silently overwrite a
published tag. A concurrency group serialises builds (`cancel-in-progress: false`).

**Manual rebuild:** **Actions → "sandbox-image" → Run workflow**, and set the
`image_tag` input (default `1.37.1-python-hybrid.3`). This path is an explicit
owner action, so it deliberately skips the immutability guard and may re-push a
tag. The workflow builds `linux/arm64` only and pushes to:

```text
ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid:<tag>
```

**The deploy waits on this image.** Before the deploy workflow triggers the
remote install it runs `scripts/deploy-image-gate.sh`, which polls GHCR until the
pinned tag's manifest exists (fail closed). That closes the race in which a
deploy started `install.sh` before the image was published — the race behind the
"OpenHands workspace ACLs not applied" warning.

**Publishing now feeds the running system.** The cut-over above makes this image
the deployment default, so a newly published tag only changes what runs once the
`.env` pin (or the default) points at it.

---

## Git workflow

```text
request -> ai/* branch -> implement + test + commit -> draft PR -> CI + review readiness -> Human Owner merge
```

Follow the [canonical root workflow](../AGENTS.md#standard-development-workflow), including
mandatory owner decisions on consequential security risks before PR creation. The documented
OpenHands sandbox has read-only GitHub credentials, so it reports the push/PR capability
limitation and hands completed work and validation evidence to an authorized Implementation
Agent outside the sandbox (see
[`../SECURITY.md`](../SECURITY.md#github-credential-separation)). That handoff preserves
the full task through PR readiness; a local commit alone does not complete it. Only the
Human Owner merges. Never enable auto-merge, bypass branch protection or delegate merge authority.

The OpenHands token is read-only. Use a fine-grained personal access token with:

- **Repository access:** Only select repositories: `hybrid-ai`, `shared-actions`, `runpod-hybrid-worker`.
- **Contents:** Read-only.
- **Metadata:** Read-only.

This is enough to clone and fetch. Do not grant Pull requests, Administration, or Workflows
permissions. The write capability (push and PR) belongs to the builder token, which stays out
of the sandbox.

The app-server used to clone with `https://<token>@github.com/...`, and git stored that URL
verbatim in `project/<repo>/.git/config`, leaving the token on disk in plain text. The pinned
agent-server (the pin that stops this is >= 1.37.0; this repo pins `1.37.1-python-hybrid.3`) no
longer writes the token into the clone URL. Detection remains the control: `./doctor.sh` runs
`scripts/check-git-remotes.sh` over the agent-clone roots and reports any `remote.*.url`,
`remote.*.pushurl`, `url.<base>.insteadOf` or `url.<base>.pushInsteadOf` that embeds a
credential, naming only the path and the config key, never the URL or the token. A finding now
FAILS the deploy (doctor exit 2 -> deploy step exit 4). The pin stops the write, detection stays
the control, and a credential still on disk is a defect.

---

## Diagnostics workflow

Generate a bundle with `./collect-diagnostics.sh`, confirm the redaction looks right, copy it
into the agent workspace, and point the agent at it using `prompts/fix-from-diagnostics.md`.
Delete it when the branch is done.

Verify redaction before exposing a bundle to any cloud-hosted model.

---

## Security summary

| Control | Mechanism |
|---|---|
| No credential access | Workspace is a clone; `.env` is not in it |
| Not internet-reachable | Binds `127.0.0.1` (UI) and `172.17.0.1` (sandbox webhooks) only; no Caddy route |
| Sandboxes can reach the API without a public port | `172.17.0.1:${OPENHANDS_PORT:-3001}` bind, reachable from the Docker bridge only, never the LAN |
| Hermes reads the clone without being able to change it | `${OPENHANDS_WORKSPACE}:/agent-repo:ro`, and the separate `${AGENT_REPOS_DIR}:/agent-repos:ro` tree |
| Hermes-only API path, no host port | internal `coder-net`, members `openhands` and `hermes` |
| No automatic merge | Human Owner merges; root workflow and branch protection on `main`; read-only sandbox credentials |
| Injection resistance | `AGENTS.md` classifies repo text and logs as untrusted data |
| Resource bounded | Memory and CPU limits so agent work cannot starve chat |
| Provider keys isolated | `${OPENHANDS_STATE_DIR}` (default `~/.openhands`), mode 0700, outside repo and sandbox |

**Residual risk, stated plainly:** the controller has Docker socket access, which is
root-equivalent on this host. The workspace clone protects the *sandbox* — the part handling
untrusted input — but anything that compromises the controller itself already has the host.
Only trusted administrators should use this service, and every diff and test result deserves
review before you push it.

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
