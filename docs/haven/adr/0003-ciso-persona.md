# ADR-0003 — Independent CISO persona

**Status:** Approved by the owner, 2026-12-22 ([#562](https://github.com/jimbobsyouruncle/haven/issues/562), [#563](https://github.com/jimbobsyouruncle/haven/issues/563)), for a like-for-like move of the existing Hermes `ciso` profile into a persona. This replaces the 2026-12-21 deferral. Approval is a design decision, not evidence: nothing here is deployed or verified until the owner completes section A of #562 on the host. (Earlier statuses: deferred by the owner, 2026-12-21; proposed implementation of recorded CISO continuity requirement, runtime profile unverified.)

## Owner decision, 2026-12-22

Create a persona named `ciso` that runs Hermes, and copy into it **all scheduled tasks, the keys they use and the historical chats of the `ciso` profile** in the shared Hermes. The daily security digest is the part worth keeping. The old shared Hermes is deleted only after at least three daily digests in a row have arrived from `ciso`, each exactly once (#565, an owner step).

This request authorizes, and only authorizes:

- copying the `ciso` profile's data, its jobs and its chats, and
- copying the credentials that profile uses, by name, from the places the shared Hermes resolves them (its own `.env` and `auth.json`, the root `auth.json` and `.env` it falls back to, and `OPENROUTER_API_KEY` from the stack environment),

into the persona `ciso`, once. It is the separate decision that [ADR-0002](0002-persona-credentials.md) requires for a live credential migration, and covers this one migration only. It does not approve the broker, rotation, another profile, another persona or any later copy.

## Decision

`scripts/persona-import-hermes-profile.sh PERSONA PROFILE` copies one named profile from the shared `hermes_data` into an existing, empty persona. The persona is created the normal way (console, app `hermes`, internet on). The script runs as root on the host and has three modes: `--check` (the default, reads only), `--apply` and `--rollback`. The operator steps are in the [persona operator guide](../../../persona-apps/GUIDE.md#import-a-hermes-profile-into-a-persona).

- **Keep the profile name.** `hermes_data/profiles/ciso/` becomes `ciso_data/persona/profiles/ciso/`. The container path stays `/root/.hermes/profiles/ciso`, so absolute paths in jobs, scripts and skills keep working. The pinned gateway serves named profiles beside `default` (multiplexing). A CI test with the pinned image proves a copied job fires from the persona ([#563](https://github.com/jimbobsyouruncle/haven/issues/563)).
- **File-level copy.** Hermes' own tools do not do this: `hermes profile export` strips credentials, and `profile create --clone-all` leaves out `cron/`, `state.db` and `sessions/`. SQLite files are copied with SQLite's backup method and checked afterwards. Sockets, locks, PID files, logs, caches and links are not copied.
- **Chats outside the profile.** WebUI chats are in `hermes_data/webui/sessions/`, shared by all profiles and tagged with a `profile` field. Only those tagged `ciso` are copied. The WebUI rebuilds its index. No other profile's chats, no untagged chat and none of the WebUI login settings are copied. `--check` reports the untagged and other-profile counts.
- **Credentials.** Only entries the `ciso` profile uses are copied: its own files, plus the root `auth.json` or `.env` entry, or the stack key, for a provider or delivery platform the profile uses and does not hold itself. If one cannot be resolved the script stops and names it (the name only, never a value). The owner may accept a named gap with `--allow-unresolved NAME`.
- **One live copy.** A job is never live in both places, including after a failed run or a reboot. `--apply` parks the source profile (Hermes' own `gateway.parked` marker, so the shared gateway stops serving its adapters and jobs, which also covers a chat-bot token that refuses two listeners) and pauses its jobs. The copy's jobs are written paused and are resumed only after the source is verified parked and paused. `--rollback` pauses the copy before it resumes the source. The source is changed only by the park marker and the pause recorded in each job. Nothing else in `hermes_data` is modified.
- **What a persona does not have.** No `/agent-repos` mount and no route to the shared stack network (Ollama, Open WebUI) or to tailnet addresses. `--check` flags jobs, scripts and model settings that refer to them. `--apply` needs `--accept-warnings` once the owner has read them.
- **Ownership and storage.** Files end owned by the persona's mapped UID/GID ([ADR-0013](0013-rootless-container-runtime.md): the reserved ID plus `HAVEN_USERNS_BASE`) with private modes (0700 and 0600), inside the encrypted persona directory ([ADR-0011](0011-persona-encryption-at-rest.md)). There is no plaintext staging copy: the script refuses a persona that is locked or not encrypted, and stages only inside the persona directory. Every path is opened without following links, on both sides.
- **Output.** Names and counts only: job names, schedules, enabled state, delivery type, credential names, chat counts. Never a key value, a prompt, a chat's text or a delivery destination.
- **Repeat and recovery.** A re-run after an interruption continues. A persona that already holds chats, jobs or another profile is refused. A persona holding a rolled-back import is refused too: create a fresh persona to import again.

## Not changed by this decision

- The email broker, recipient allowlist enforcement and read-only research scopes in the 2026-12-21 text stay **deferred**. This is a like-for-like move of existing keys, not a redesign of how the digest is sent.
- The `ciso` persona holds **no GitHub write, merge or deploy credential**, unless `--check` shows the digest needs one and the owner agrees to it in a separate decision. The profile's own `.env` is copied whole, so the owner reads the credential names in `--check` before `--apply`.
- Coder does not inherit CISO mail permissions. The `developer` persona starts fresh and takes nothing from the old team profiles (#564).
- The copy runs once, as an owner step on the host. No pull request deletes `hermes_data` and no automation runs the import.

## Retirement of the shared Hermes (#565, 2026-12-24)

The owner accepted the daily digests from `ciso` and the shared `hermes-agent` service was removed: its Compose overlay, its `hermes.<TLS_DOMAIN>` and LAN routes, its Hub and status entries, its doctor checks and the agent-repo reference sync that only it read. Its secret guard, WebUI guard, shellcheck, gateway and pinned-code checks now run against each persona's Hermes container. No deploy, script or migration deletes `hermes_data`; the backup copies it while it exists and `restore.sh` still restores it from older snapshots. The persona name `hermes` stays reserved.

**Rollback** is reverting that change and deploying. `hermes_data` is untouched, so the service returns with the state it had. Before it is used again, `ciso` must be disabled or its jobs paused, or each job runs twice.

## Alternatives and consequences

Combining CISO and Coder reduces setup but violates least privilege; separate personas add scheduling and monitoring overhead. Leaving the digest in the shared Hermes (the 2026-12-21 choice) keeps the shared agent, which the owner no longer wants.

- **The same credential in two places.** `OPENROUTER_API_KEY` is shared by the stack and, after the copy, the persona. Rotating it later means changing both. Revoking keys that only the old profiles used is owner step C of #562.
- **Pin-dependent.** The copy relies on the gateway multiplexing named profiles and on Hermes' job and `gateway.parked` formats at the pinned commit. A Hermes pin bump invalidates the CI test and this decision's evidence; redo them.
- **Backups.** Earlier backups keep the profile in `hermes_data` until retention expires, about six months, whatever happens to the live copy.

## Acceptance

Offline tests with a synthetic multi-profile `hermes_data` cover job, key and chat selection; no other profile's data copied; the root-credential fallback; a refused non-empty persona; interruption and re-run at every step; rollback; ownership and modes; and no secret in output or logs. A test with the pinned Hermes image shows a copied job firing once from the persona and not from the source. The owner check after deploy is section A of #562, including at least three daily digests in a row from `ciso`, each arriving once, the digest still arriving after a reboot, and a backup that captured `ciso`.

## Earlier text (2026-12-21, kept for the deferred parts)

Migrate the existing Hermes CISO profile into a separate Haven persona while preserving its **daily security digest schedule, recipients, format and research sources**. Verify those settings on the actual host first. CISO gets scoped read-only security research and an email broker with a recipient allowlist, but no default GitHub write, merge or deploy. Coder does not inherit CISO mail permissions. Memory, credentials and inference policy remain scoped. Email transport and scheduler implementation remain open; the broker, allowlist and research scopes stay deferred as above.
