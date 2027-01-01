# `.github/` — Continuous Deployment

| File | Purpose |
|---|---|
| `workflows/deploy.yml` | Validates and deploys the exact current main commit from an owner-merged PR. |
| `workflows/validate.yml` | Reusable source validation (`workflow_call` only). Called by `sast-checks.yml` for source checks. Holds no secrets. |
| `workflows/agent-context.yml` | Checks the checked-in `REPO_MAP.md` and `CODE_INDEX.md` are fresh on every pull request. Read-only; never commits. |
| `workflows/sast-checks.yml` | The pull-request gate, with ShellCheck, Semgrep, source validation, CodeQL and the Hermes non-root smoke test. |
| `workflows/pr-update-train.yml` | After each push to `main`, updates the oldest auto-merge PR that is behind, one at a time. Holds no repository permissions; uses an owner PAT only from a main-only environment. |
| `dependabot.yml` | Weekly PRs for GitHub Actions and supported Dockerfile image pins. |

---

## What this does

The owner merge authorizes deployment. The main push workflow compares the push
base and merge tree and skips deployment for changes confined to project prose
under `docs/`, the root README and context maps, and the CI guide. Markdown
used as runtime input and changes to workflows, installers, or image pins
follow the ordinary deploy path.

On an application change, the deploy workflow checks the exact current main
merge, verifies that its tree matches the up-to-date PR head, and confirms both
required GitHub Actions checks succeeded before the merge. The main ruleset
requires an up-to-date PR, both existing checks and an empty bypass list.
Source validation, ShellCheck, Semgrep, CodeQL and applicable ARM64 checks run
before merge. The deployment eligibility job keeps the name
`validate / Validate sources` so the installed bootstrap can authorize the
first upgrade through desired-state reconciliation. The bot's owner-merged
context-map PRs stay deployment-neutral.

For the installed host transition, see the [one-time Jarvis bootstrap](../deploy/README.md#one-time-jarvis-bootstrap).
Clearing `HAVEN_AUTOMATIC_DEPLOYMENT` pauses new candidates. Drain queued and
running jobs before host maintenance. A newer main commit can supersede a
waiting candidate, including when the newer change is docs-only. Merge another
deployable change to pick up the pending application changes.

### Source validation

The PR gate calls `validate.yml`.

| Check | What it catches |
|---|---|
| `bash -n` on every `*.sh` in the repo | Syntax errors, unbalanced quotes |
| `py_compile` on every `*.py` in the repo | Python syntax errors, including `status/app.py`, which is bind-mounted with no build step |
| `build_pipe.py --check` | A forgotten rebuild — the pasted pipe not matching its reviewed sources |
| `pip install httpx==0.28.1` | Installs the pinned dependency the behavioural tests import (`runpod_core.py` imports `httpx`, which the job does not otherwise install) |
| `test_refactor.py` | Regressions in mesh enforcement, credential scrubbing, truncation detection |
| `scripts/test-bootstrap.sh` | Regressions in the one-time host bootstrap: account/layout creation, the layout/stack env split, migration moves, refusal exit codes, and no-secret-in-output |
| `scripts/test-userns-setup.sh` | New-host `userns-remap` setup (#554): new host, re-run on a remapped host, existing hosts left unchanged, id range and `daemon.json` conflicts, mapped owners for new data directories; offline, with stubs |
| `docker compose config`, both files | Malformed compose file or Hermes overlay |
| **Caddy allowlist assertion** | A sensitive route losing its `trusted_only` IP allowlist |
| **Hermes gateway pin assertion** | The `hermes -p default gateway run --replace` CMD being dropped from `hermes/Dockerfile` |
| **WebUI pin assertion** | The WebUI agent dir, interpreter, server cwd, local-venv disable, WebUI commit pin, or `--skip-agent-install` being dropped from `hermes/Dockerfile` |
| **Secret assertion** | Fails the build if `.env` or a data folder was ever committed |

That last check is the one worth understanding. If `.env` somehow got committed, this stops the deploy and tells you. Note that by then the credentials are already in git history and **must be rotated** — deleting the file in a later commit does not remove it from history, and anyone with a clone still has a copy.

The old advisory ShellCheck step is gone from validation. It was `continue-on-error`, so it never blocked anything. The blocking ShellCheck job in `sast-checks.yml` covers the same ground and does fail the gate.

### Production job

Only runs if `validate` passed.

1. Joins the tailnet as an ephemeral node tagged `tag:ci`
2. Confirms the Pi is reachable, retrying for ~50 seconds while mesh routes establish
3. Connects as the dedicated `haven-deploy` account and sends exactly one command string, `deploy <sha>`, through `scripts/deploy-trigger.sh`
4. The forced command starts `haven-deploy@<sha>.service`. The root bootstrap
   requires same-attempt deployment eligibility and checks the requested SHA against current
   main in both GitHub and its fetch. It stages the candidate, checks recovery
   artifacts, and snapshots the previous checkout and controls before switching.
5. The host verifies the proxy, enabled Compose services, application health and
   canonical wiring in `ExecStartPost`. The job stays pending until the root
   required health and security checks pass. See the [deployment runbook](../deploy/README.md).

**Why the runner no longer runs a shell script on the Pi.** The deploy account's
SSH key is pinned to ONE forced command. It cannot run git, a shell, or a second
command. All the host-side work lives in the tracked scripts the unit runs. This
is what removes the admin-account login from the deploy path.

---

## The pull-request gate

`sast-checks.yml` is the one workflow that runs on every pull request to `main`. It has no `paths:` filter on its triggers, so a docs-only pull request still produces the `Security & SAST gate` check the branch ruleset requires. Source validation selects component steps as described below. The only whole job that is filtered is `hermes-nonroot-smoke`, and only by an in-workflow `changes` job: it is skipped only when the shared component mapping finds no path that can reach it. Every other job stays unfiltered; `schedule`/`workflow_dispatch` run full validation. It runs on `pull_request` (opened, synchronize, reopened — not `ready_for_review`, so marking a draft ready re-runs nothing), on manual `workflow_dispatch`, and on a weekly `schedule` (Mondays) for a CodeQL baseline and a Semgrep rule-drift check. There is no push-to-main trigger.

| Job | Check | What it catches |
|---|---|---|
| `shellcheck` | ShellCheck (Bash) | Common shell scripting bugs. Blocking. |
| `semgrep` | Semgrep (`--config auto --error`) | SAST findings from the community rulesets. Blocking. On a pull request it scans only the files the PR changed (`--baseline-commit` against the PR base SHA); `workflow_dispatch` and the weekly `schedule` keep the full-tree scan. |
| `validate` | `Validate sources` | Calls reusable `validate.yml` for source tests. |
| `codeql` | `Analyze (python)` and `Analyze (actions)` | CodeQL advanced setup for Python and GitHub Actions. |
| `changes` | Detect Hermes changes | Diffs the exact PR base SHA against HEAD using the shared component mapping (including full fallback), passing the SHA through `env:`. Fails closed (`set -euo pipefail`); an empty base (schedule, dispatch) sets the smoke to run. No third-party action. |
| `hermes-nonroot-smoke` | Hermes non-root smoke | Builds the Hermes image as uid/gid `10001` and runs it as `10001` with `--cap-drop ALL --security-opt no-new-privileges`, no secrets, and a `10001`-owned `/root/.hermes` seeded with a **decoy** agent (a valid Agent source root that writes a marker if imported). Checks `id -u`, HTTP 200 on 8501 within 180 s, liveness at +60 s, the gateway is up, and the local kanban patch is in `/opt/hermes-agent`. Then the pinning checks: PID 1 maps Python only from `/opt/hermes-agent` (never `/root/.hermes`), the decoy marker is absent, one `/api/onboarding/status` request (which imports `run_agent`) answers 200, `bash -lc 'command -v hermes'` resolves to `/usr/local/bin/hermes`, and `docker diff` shows no change under `/app` or `/opt`. Prints `docker diff` (paths only). Skipped only when the `changes` job successfully finds no path that can reach the smoke. |
| `gate` | **`Security & SAST gate`** | The single required check. Always runs; requires `success` from every job, with one exception: `hermes-nonroot-smoke` may be `skipped`, and only when `changes` succeeded. A `failure` or `cancelled` anywhere still reds it. |

**CodeQL advanced setup.** CodeQL previously ran as GitHub "default setup", a dynamic workflow GitHub created and ran on each pull request and each push to `main`. This workflow replaces it with advanced setup: a checked-in `codeql` job, pinned to `github/codeql-action` `33d7b85da1a04171e211befe2c739303b9a4c066` (`v4.39.3`), analysing `python` and `actions` with `build-mode: none`, publishing under the category `/language:<lang>`. Results also appear on the weekly schedule run under **Security → Code scanning**. The `codeql` job is the only job that widens permissions, adding `security-events: write` and `actions: read`; the workflow default is `contents: read`.

**One gate.** Branch protection needs one check, not several. `gate` depends on all six jobs with `if: always()`, so it runs even when an earlier job fails or is cancelled. It prints each result and exits non-zero unless every result is `success`. The single exception is the Hermes non-root smoke, which may be `skipped` — and only because the `changes` job, itself required to succeed, proved the pull request cannot change the image the smoke builds. A failure or a cancellation anywhere, and a skip by any job other than `hermes-nonroot-smoke`, all fail the gate.

### Component validation policy

The required names remain **Security & SAST gate** and **Check agent context maps**
(enforced by the main ruleset). Validation runs as four parallel jobs
(`persona`, `deploy`, `host`, `services`), and native step conditionals pick each
job's tests. Every test step names exactly one group; the selection regressions
fail if one does not. The `Validate sources` result the gate reads succeeds only
when all four jobs do. The `services` job caches the Caddy test image, keyed by
everything in `caddy/`; that image is never published or deployed. The small
[switch table](../scripts/ci-components.py) emits booleans for those conditionals.
It compares the exact PR base SHA to HEAD with NUL-delimited paths and renames
expanded into both paths. Invalid/missing PR metadata or Git failure fails
every job; it cannot silently skip tests. Unknown paths select full validation.
`changed_only` defaults to false; only the SAST caller opts in, and only PR
events use selection. Deployment, weekly and manual SAST runs stay full.

| Changed boundary | Tests and direct/shared consumers | Independent test boundary |
| --- | --- | --- |
| `backup/`, named backup fixtures | Backup/restore safety, system units, timers, container control; status backup socket/log mounts; doctor; remote deploy and verifier; installation-root restore identity | Restic/Docker/systemctl fixtures and scratch SQLite/Git trees; no cloud credentials |
| `auth/`, password reset and named auth fixtures | Auth behavior, installer env escaping, reset; TLS/auth rendering, real Caddy, allowlists and headers | Python login fixtures; stubs for password reset/installer; dummy credentials and isolated Caddy |
| TLS check, Caddy image, named TLS fixtures | Proxy plus auth tests, Compose configuration and render matrices | Stub render tests offline; real TLS loopback and Docker Caddy tests require local sockets/engine, not production |
| Status app/tests, image and named status fixtures | Status probes, private backup API, status mount and log contracts, verifier and Compose. The status ARM64 workflow qualifies the image and mounted app. | Temporary files, mocked DNS/API, real local Unix socket |
| `openwebui/` | Generated pipe and behavioral tests; status wake probe and doctor API/mesh consumers | httpx/mock streams and synthetic worker responses; no worker source or live RunPod |
| `hermes/`, secret-guard fixture | Guard installation/negative input tests, password reset, image pin assertions and Compose; separate ARM64 non-root smoke | Guard fixtures are offline; smoke builds pinned upstream dependencies and starts a local isolated container |
| `admin/web/`, the console agent script and its CLI (`admin`) | Agent and web console tests, deploy wiring install, TLS/Compose render. The agent's systemd unit and Compose file stay full. | Stub persona scripts, real loopback and Unix sockets; no root or Docker |
| `scripts/haven-secrets.py` and its test (`secrets`) | Encryption fixtures (which run the secret store tests), admin agent | Fake provider and fixture device key |
| `persona-apps/`, named persona scripts and fixtures (`persona`) | Provisioning, archive/restore/delete, encryption, app declaration and launcher, profile import, published ports, admin agent, doctor persona checks. `persona-firewall.py`, `persona-keys.py`, the boot scripts and shared libraries stay full. | Scratch data directories and fixture keys |
| Hermes profile import scripts and fixtures (`import`) | Profile import fixtures | Synthetic multi-profile data |
| userns rehearsal, cutover and re-own scripts and fixtures (`userns`) | Mapped-ID reader, new-host setup, rehearsal harness | Stubbed host commands; no production daemon |
| Doctor and named doctor fixtures | Doctor plus backup/status/inference contracts, remote deployment exit mapping and verifier | Stubbed host/API commands; healthy/degraded/failing states, no production diagnosis |
| Shared paths (including TLS helpers and Caddy routing/auth templates), install/deploy mechanics, firewall/isolation, CI configuration/selection, unknown paths | Full existing suite, including provenance, authorization, destructive restore and rollback protections | Existing fixtures; no live destructive restores |
| Markdown, LICENSE, generated navigation maps | Universal baseline only | No component behavior changes |
| Context generator, freshness checker and its fixture | Universal baseline and the required Agent context job | Agent context generation and freshness fixtures exercise these files directly |

The `admin`, `secrets`, `persona`, `import` and `userns` rows also run the shared
path helper tests, which scan every script in the tree. The selection
regressions fail when a test step names a file from one of these rows but is not
selected by it.

Groups explicitly include their consumer tests rather than assuming directories
are independent. Test-script changes follow the same boundary; new/unclassified
tests select full validation. Group expansion is intentionally conservative,
not a recursive graph: the table directly lists tested consumer coverage.
The [offline selection regressions](../scripts/test-ci-components.py) exercise
backup/auth/docs/shared/CI changes, unions, unknown paths, deleted/renamed code,
invalid bases, and actual workflow selection. They also execute the aggregate
gate with failure, cancellation, missing and unexpected skipped results.
The smoke may be skipped only when a successful detector explicitly requests
that skip. The selector lists what the ARM64 smoke uses (the Hermes image, the
persona scripts it starts and the libraries they source) and what is known not
to reach it, such as `install.sh` or `admin/`. Any other path runs the smoke. Its
two long persona steps, coexistence and the copied job, are each skipped when
the change can only affect the other. The regressions follow the smoke's scripts
and fail when one of them is not listed.

| Check | Before #214 | After #214 | Cost / security rationale |
| --- | --- | --- | --- |
| Syntax, tracked-secret/state checks, masked-literal guard | Every PR | Every PR | Fast whole-tree baseline; includes newly added languages' files without maintaining file lists |
| ShellCheck, diff-aware Semgrep, Python/Actions CodeQL | Every PR; weekly/manual whole scans | Unchanged | Preserve SAST and secret rule coverage; avoid a security-scanner migration in this change |
| Source behavior/config tests | All 71 workflow steps | 73 possible steps including selector and its tests; fixture selection: backup 33, auth 25, docs 9; shared/CI 73 | Execute existing affected tests; no weakened assertions |
| Hermes ARM64 smoke | Image/workflow paths; weekly/manual | Image, shared/unknown, workflow or selector paths; weekly/manual | Real non-root image behavior; conservative fallback on selection changes |
| Deployment eligibility / health | Protected PR merge, exact-SHA provenance, doctor | Runs at deployment | Source checks run in PR CI |

Timing reference: [PR #213 source-validation job](https://github.com/jimbobsyouruncle/haven/actions/runs/43983948151/job/133707372734)
at tested head `7b2797a54dd87ea18fa869a39eb91352271ada5c` took
12m45s (including job setup/cleanup). Its shell/Python syntax steps totaled 2s;
backup fixtures 26s, auth 12s, remote-deploy fixtures 204s and dynamic port-80
Caddy tests 90s. These explain why unrelated suites are omitted; they are
historical measurements, not promises of current PR wall time. Selection counts
are executable fixture evidence, not separate GitHub PR runs. Queue/setup/cache
and unchanged SAST jobs still bound end-to-end latency.

No behavior suite was proven obsolete. Several tests render overlapping Caddy
variants, but the stub tests isolate helper errors while real Caddy tests catch
adapter/runtime rejection and HTTP routing; retain both for proxy/auth changes.
Doctor fixtures test the diagnostic behavior itself, not a second operational
health gate. `scripts/deploy-remote.sh` remains the runtime authority via
`doctor.sh --no-cloud`: 0 healthy, 1 warning/degraded (deployment warns), 2 failure
(deployment fails), and a missing doctor fails closed. Existing remote-deploy
and doctor fixtures cover these semantics and asleep/optional components.
Exact-SHA assertions and the host health and security checks are
unchanged. CI never runs doctor against production or requests live cloud work.

Known coupling (tracked in [#217](https://github.com/jimbobsyouruncle/haven/issues/217)): installer render tests extract sections of the large installer;
backup/status share log paths, Unix socket permissions and system-unit wiring;
doctor fixtures must stub multiple host commands. Full validation for shared or
installation changes contains this risk without a platform rewrite. Follow-up
refactoring should retain these contracts and fixtures before narrowing further.
Caddy builds, package installs and the ARM64 smoke require approved public
package/image sources; they are not fully offline. Runtime integration and live
restore evidence remain separately authorized operational work.

Run focused checks locally, for example `python3 scripts/test-ci-components.py`
for changes to component selection. CI supplies slower integration, SAST and
ARM64 evidence. Local parity still offers full/static modes when needed.
Manual full validation is **Security & SAST Checks → Run workflow**. The Monday
schedule also runs full validation.

The main ruleset currently requires both PR gate checks but allows out-of-date
branches and lacks a pull-request requirement. Before removing the deployment
source job, require PRs and up-to-date branches on main while preserving the
existing required checks and no bypass actors. The installed root bootstrap
also checks for that source job in the active deployment attempt. Its policy
must support the replacement before a merge can remove the job. See the
[host policy transition](../deploy/README.md#one-time-jarvis-bootstrap) for the
existing bootstrap handoff pattern.

---

## Keeping the pins current (Dependabot)

`dependabot.yml` keeps the SHA-pinned actions in the workflows current. It opens one grouped pull request weekly on Sunday at 22:00 America/New_York (all actions in a single group, commit prefix `ci`, at most 5 open at a time) that bumps every pin it finds.

Dependabot also proposes supported Dockerfile base image updates (`/auth`, `/hermes`, `/status`, `/caddy`) and, through the `docker-compose` ecosystem, updates to the persona app image pins in `persona-apps/files/compose.yml` and `persona-apps/sample-web/compose.yml` (`/persona-apps/files`, `/persona-apps/sample-web`; weekly, 7-day cooldown, at most 5 open). Keep the tag next to the digest in those pins. Review each such PR as a change that reaches every persona on the next deploy. These pins still move by hand:

| Pin | Where | Why Dependabot does not cover it |
|---|---|---|
| `semgrep/semgrep:1.179.0@sha256:93963d…` | `workflows/sast-checks.yml` | Container image tag and digest, not an action |
| Compose template defaults | `docker-compose.yml.tmpl` and overlays | Environment defaults and generated manifests need coordinated edits |
| `httpx==0.28.1` | `workflows/validate.yml` | pip pin inside a workflow step |
| shared-actions `ref:` | `workflows/agent-context.yml` | A non-action git ref outside Dependabot's scope |
| Tailscale `version: '1.104.1'` | `workflows/deploy.yml` | An action input, not a versioned dependency |

---

## Agent context maps and freshness check

`REPO_MAP.md` and `CODE_INDEX.md` at the repository root are small, generated maps of the tracked tree. Coding agents read them instead of whole-code dumps, so context stays small and answers stay fast. The measured cost of that first read, and the layouts compared against it, are recorded in [`../docs/agent-context-index-design.md`](../docs/agent-context-index-design.md).

The **Agent context** workflow (`workflows/agent-context.yml`) enforces that they are fresh. On every pull request to `main` it checks out the generator at a pinned commit from `jimbobsyouruncle/shared-actions`, runs the fixture test (`scripts/test-check-agent-context.sh`), and runs `scripts/check-agent-context.sh` against the committed maps. The checker uses the same Haven wrapper as local regeneration. It preserves Dockerfile base image names and stage structure while omitting image tags and digests. Read the Dockerfiles for current pins.

Each map has one size limit, `MAX_BYTES` (57344 bytes) in `scripts/generate-agent-context.py`. Local regeneration and the check both enforce it after normalization, and both print each map's size and remaining headroom. The upstream generator gets a wide sanity bound (`4 * MAX_BYTES`) so it never rejects a map that fits once normalized. The budget was raised from 40 KiB to 48 KiB when the admin console used up the headroom (#372), and to 56 KiB when sign-in through Kanidm did (#690); it is a ceiling, so agents read only what the maps contain. Method signatures omit the implicit `self`/`cls` parameter. Python test files keep their classes, but helpers and individual `test_*` case names are omitted, and shell tests and Python test files with no class have no heading, to leave room for production symbols. When headroom runs low, trim low-value entries in the wrapper before raising the limit, and never weaken the freshness comparison.

The check exits `0` when both maps match a fresh run. It exits `1` when a map is stale or missing, or when a retired `CONSOLIDATED_*.md` is still tracked. It exits `2` on a usage error or a generator failure, including a map over the size limit.

For each implementation PR update, including documentation-only changes, finish editing and stage intended additions and removals. From the repository root, set `GENERATOR` to the absolute path to the `agent-context/generate.py` at the exact commit pinned in `workflows/agent-context.yml`. Then regenerate and verify the maps before committing and pushing:

```bash
python3 scripts/generate-agent-context.py "$GENERATOR"
bash scripts/check-agent-context.sh "$GENERATOR"
git add -- REPO_MAP.md CODE_INDEX.md
```

Read-only reviews leave the maps as checked in.

The freshness workflow holds `permissions: contents: read`, adds no write permission, and never commits or pushes. The maps land only through reviewed pull requests.

No workflow regenerates or commits the maps after merge. The former post-merge committer (`agent-context-committer.yml`) was retired under #316: across all 181 of its runs from 2026-10-20 to 2026-12-09 it never opened a refresh PR, and every first-parent `main` commit in that window passes the pinned freshness check. The ruleset on `main` requires `Check agent context maps` with the up-to-date-branch policy, so a merged tree has already passed the check. If `main` is ever found stale, repair it with a normal reviewed PR that regenerates the maps with the pinned generator.

## PR update train

The `main` ruleset requires an up-to-date branch, so each merge leaves every
other open PR behind. `workflows/pr-update-train.yml` updates only the next
one. It runs when **Deploy Control Plane** completes for a push to `main`, and
on manual `workflow_dispatch` from `main`:

1. **Deploy gate.** Read the Deploy Control Plane run for the current `main`
   SHA (with the job's read-only `GITHUB_TOKEN`, `actions: read`). Continue
   only if it succeeded or was skipped. If it is queued or running, or no run
   exists yet, stop; its completion starts the train again. If it failed, was
   cancelled or timed out, stop with a warning and a step summary: the train is
   **paused**, so auto-merge cannot stack more changes on a half-updated host.
   A successful **Re-run all jobs** of that deploy, or the deploy of a fix the
   owner merges, resumes it.
2. List open, non-draft PRs into `main` from this repository that have
   auto-merge enabled, oldest first.
3. Skip a PR that is up to date with a failed, cancelled or otherwise
   unsuccessful required check (`Check agent context maps`, `Security & SAST
   gate`), so it cannot stall the train.
4. Stop if a PR is up to date and its required checks are pending, not yet
   started or green. It is in flight, and auto-merge lands it.
5. Otherwise call `PUT /pulls/{n}/update-branch` with `expected_head_sha` on
   the first PR that is behind, then stop. Its checks run once. Its merge
   pushes `main`, deploys, and that deploy's completion starts the next run.
6. On a merge conflict, label the PR `needs-update`, comment once and try the
   next PR. The label is removed once the PR updates cleanly or is up to date.
   If the head moved during the call, the run stops; the next merge or a
   manual run retries. Any other API error fails the run.

The job has no checkout, runs no PR code and gives `GITHUB_TOKEN` only
`actions: read`, used for the deploy gate. It has no `pull_request` or `pull_request_target` trigger, so a
branch cannot run its own copy of the workflow with the token. The token is
released only by the `pr-update-train` environment, whose deployment branch
policy allows `main` only. Without the secret the run logs a notice and
succeeds. `scripts/test-pr-update-train.py` runs the workflow script against a
fake `gh` offline; `validate.yml` and `scripts/ci-parity.sh` run it.

Limits: the token has no **Workflows** permission, so when `main` has changed
a file under `.github/workflows/` since a PR's base, GitHub refuses that PR's
update and the run fails. Because each merge waits for its deploy (about 10 to
60 minutes on Jarvis), the train lands at most one PR per deploy. Click **Update branch** on that PR by hand; its merge
restarts the train. Enabling auto-merge does not start the train. When no PR is in flight,
click **Update branch** on the first PR once or run the workflow manually. An
up-to-date green PR that auto-merge cannot merge, for example one blocked by
another ruleset rule, holds the train until it is merged or auto-merge is
disabled.

### Owner setup

The train is off until the owner does all of the following:

1. In **Settings → General → Pull Requests**, enable **Allow auto-merge** and
   **Always suggest updating pull request branches**. Leave the `main` ruleset
   unchanged.
2. Create a fine-grained personal access token for this repository only, with
   an expiry, and **Contents: write** and **Pull requests: write**. Do not
   grant **Workflows**. A branch update made with the built-in `GITHUB_TOKEN`
   does not start the `pull_request` checks, so a PAT is required.
3. Create the environment `pr-update-train` with deployment branches limited
   to **Selected branches** → `main`, and add the token there as the
   environment secret `PR_UPDATE_TOKEN`. Do not add it as a repository
   secret.
4. Enable auto-merge on a PR when it is ready to merge. Agents never enable
   auto-merge.

The PAT acts as the owner. With Contents and Pull requests write it could
also merge a green, up-to-date PR or enable auto-merge, so only reviewed code
on `main` can read it. It is a scoped exception recorded in
[ADR-0004](../docs/haven/adr/0004-github-epic-governance.md#amendment-2026-12-18-pr-update-train-token-387):
the workflow only updates branches and never merges or enables auto-merge. To stop the train, delete the secret or the
environment. Rotate the token before it expires.

---

## Headless deploy (active after bootstrap)

`deploy/` and `scripts/deploy-*.sh` hold the pieces of a **headless
deploy**: a dedicated, unprivileged `haven-deploy` account with a
forced-command SSH entrypoint that can do exactly one thing — start the system
unit `haven-deploy@<sha>.service` for a 40-character commit.

**This path is now the deploy.** `deploy.yml` connects as the dedicated
`haven-deploy` account and sends exactly one command string, `deploy <sha>`,
through the tracked client `scripts/deploy-trigger.sh`. It no longer logs in as
the admin account and no longer runs a shell script on the Pi. The ancestor
check, the reset to that exact commit and the `HEAD` assert all run inside
`scripts/deploy-instance.sh`, which the system unit runs as root.

It becomes fully active when the owner runs **card F**, `scripts/bootstrap.sh`,
which installs the unit, the polkit rule, the scripts and the `authorized_keys`
line on the host and creates the account as a system account with `/bin/sh` and
a locked password (sshd runs the forced command through the login shell). Once
bootstrap and the production environment are ready, owner merges take this path. The bootstrap
installs those files once; `install.sh` re-applies the unit and the polkit rule
on every deploy, so a change to either file reaches the host without a by-hand
copy (effective from the next instantiation). See
[`../deploy/README.md`](../deploy/README.md) for the `authorized_keys` line, the
install locations, the refusal exit codes and the least-privilege statement.

The account holds no login beyond the forced command (its password is locked), no
sudo, and is in neither the `docker` nor the `systemd-journal` group. The polkit
rule grants only
`start` of a matching unit.

---


## Why your data is safe during a deploy

`git reset --hard` is a destructive command, and seeing it in a deploy script should make you pause. It is safe here because of a specific chain of guarantees:

| Guarantee | Mechanism |
|---|---|
| Backup credentials are untouched | They live in `~/.config/hybrid-ai-backup/` (or `/etc/credstore/hybrid-ai-backup/` in system mode), outside the repo entirely |
| `webui_data/` and `ollama_data/` are untracked | Listed in `.gitignore`, so `git reset` cannot see or touch them |
| `.env` survives | Also gitignored. `install.sh` reads existing values and preserves them |
| Login sessions survive | `WEBUI_SECRET_KEY` is reused, not regenerated, so cookies stay valid |
| Containers are never destroyed with volumes | The workflow runs `up -d`, never `down -v` |
| Failure is visible | A health-check failure fails the build with logs attached, and a `doctor.sh` exit 2 fails the build after the health report prints |
| Validated revision is what runs | The deploy asks the host to run exactly the `github.sha` CI validated. `scripts/deploy-instance.sh` refuses unless it is an ancestor of `origin/main`, resets to it and asserts `HEAD` equals it, and `scripts/deploy-remote.sh` re-asserts `HEAD` before reprovisioning |

The deploy prints disk usage of both data folders after the run, so every deploy leaves an audit trail showing nothing shrank.

---

## Setup

### 1. Generate a deploy SSH key

On your own machine — **not** on the Pi:

```bash
ssh-keygen -t ed25519 -C "github-actions-hybrid-ai" -f ~/.ssh/haven_deploy
```

Install the **public** half on the Pi through the bootstrap, which writes it to
the dedicated `haven-deploy` account and pins it to the forced command:

```bash
sudo ./scripts/bootstrap.sh --deploy-pubkey ~/.ssh/haven_deploy.pub
```

Do not copy it to the admin account with `ssh-copy-id`: the deploy no longer logs
in as the admin account. See [`../deploy/README.md`](../deploy/README.md) for the
`authorized_keys` line and the install locations.

### 2. Create a Tailscale OAuth client

Tailscale admin console → **Settings** → **OAuth clients** → **Generate**:

- Scope: **`auth_keys`** (write)
- Tags: **`tag:ci`**

Save both the client ID and the secret.

### 3. Add the ACL rule

Admin console → **Access controls**. Without this, the runner joins the network but is not permitted to reach your Pi:

```jsonc
{
  "tagOwners": {
    "tag:ci": ["autogroup:admin"]
  },
  "acls": [
    // Your own devices can reach everything
    { "action": "accept", "src": ["autogroup:member"], "dst": ["*:*"] },

    // CI runners: SSH to the Pi only. Nothing else.
    { "action": "accept", "src": ["tag:ci"], "dst": ["100.x.x.x:22"] }
  ]
}
```

Replace `100.x.x.x` with your Pi's address from `tailscale ip -4`. Keep this rule as narrow as it is — the CI runner needs exactly one port on exactly one host.

### 4. Set up the production environment

In GitHub **Settings → Environments → production**, allow only the `main`
branch and set the credentials below as environment secrets. Keep production
credentials out of repository-wide and organization-wide Actions secrets
available to this repository. The workflow needs no required environment
reviewer after the one-time transition.

| Secret | Value | Where to get it |
|---|---|---|
| `TS_OAUTH_CLIENT_ID` | OAuth client ID | Step 2 |
| `TS_OAUTH_SECRET` | OAuth client secret | Step 2 |
| `PI_TAILSCALE_FULL_DOMAIN` | The Pi's MagicDNS name, e.g. `jarvis.tailXXXX.ts.net` | `tailscale status` on the Pi — the peer's `DNSName` without its trailing dot. Use the name, not the address: a re-registered Pi keeps its name but can change its mesh address |
| `PI_SSH_KEY` | **Private** key contents | `cat ~/.ssh/haven_deploy` — include the BEGIN and END lines. The matching public key is pinned to the forced command on the `haven-deploy` account |
| `PI_SSH_HOST_KEY` | The Pi's SSH host key fingerprint | `ssh-keyscan -t ed25519 $(tailscale ip -4) \| ssh-keygen -lf -` on the Pi — use the SHA256:... field, not the raw known_hosts line |
| `PI_SSH_USER` | **Unused** | May be deleted by the owner |
| `PI_REPO_PATH` | **Unused** | May be deleted by the owner |

> `PI_SSH_KEY` takes the **private** key. That is correct and expected — GitHub needs it to authenticate. It is stored encrypted and masked in logs. This is also why the key should be dedicated to this purpose and authorised only on the Pi, never a key you use elsewhere. It is now the key for the dedicated `haven-deploy` account, and its `authorized_keys` line pins it to the forced command.

> `PI_SSH_USER` and `PI_REPO_PATH` are unused. The deploy no longer logs in as
> the admin account (the login name is the literal `haven-deploy`), and the
> remote path is resolved on the host by `scripts/deploy-instance.sh`. The owner
> may delete both secrets.

### 5. Enable the installed deployment path

After the host is ready, set the repository variable
`HAVEN_AUTOMATIC_DEPLOYMENT=enabled`. Review the next application merge in
Actions and confirm the exact SHA reached the installed host.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `Pi ... is unreachable over the tailnet` | ACL rule missing, or Pi offline | Verify the `tag:ci` ACL; check `tailscale status` on the Pi |
| SSH `permission denied (publickey)` | Wrong key, or public half not installed | Re-run `sudo ./scripts/bootstrap.sh --deploy-pubkey ~/.ssh/haven_deploy.pub` on the Pi; confirm you pasted the **private** key into the secret. `ssh-copy-id` will not work — the deploy account's key is pinned to the forced command |
| `RUNPOD_API_KEY missing and --non-interactive was requested` | `.env` does not exist on the Pi yet | Run `./install.sh` interactively on the Pi once first |
| `Open WebUI failed its health check` | Container did not start | The workflow output includes the last 50 log lines — read those |
| OAuth client errors | Wrong scope or missing tag | Client needs `auth_keys` write scope and `tag:ci` |
| Automatic deploy job skipped | Activation variable absent or not `enabled` | Check the one-time transition and the activation variable |

---

For a transient pre-activation failure while the SHA is still current main,
rerun **all jobs** from the original push run. After a host failure, inspect the failed step before retrying. See the [deployment runbook](../deploy/README.md).

## Security notes

- **Least privilege.** The workflow declares `permissions: contents: read`. It can read your code and nothing else.
- **Ephemeral identity.** The runner's tailnet membership exists only for the duration of the job.
- **Narrow ACL.** `tag:ci` reaches port 22 on one host. Not your laptop, not the GPU pod.
- **Concurrency lock.** `concurrency: deploy-control-plane` prevents two runners reconfiguring the Pi simultaneously.
- **Secret masking.** GitHub redacts secret values from logs automatically — but avoid `echo`-ing them regardless, since masking is pattern-based and not infallible.
- **Rotate the deploy key** if you ever suspect the repository was accessed by someone else.
