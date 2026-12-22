# ADR-0010 — Secret-guard integrity against the Hermes runtime uid

**Status:** Approved by the owner on 2026-12-17 for
[issue #359](https://github.com/jimbobsyouruncle/haven/issues/359), with
option A as the target fix. **Revised by the owner on 2026-12-18
([#392](https://github.com/jimbobsyouruncle/haven/issues/392)): option B
replaces option A as the target fix** (see
[Current decision](#current-decision-2026-12-18-option-b)). It is tracked in
[issue #365](https://github.com/jimbobsyouruncle/haven/issues/365). Option C
stays the interim control and is adapted to the new layer. The owner accepted
the remaining risk until the target fix ships (see
[Accepted risk](#accepted-risk)). **Option B is implemented (PR #405, merged 2026-12-19)
and deployed; `doctor.sh` on Jarvis on 2026-12-19 reported it in force.** What is
and is not proven is in [Implementation status](#implementation-status-2026-12-22-556).
*History: until 2026-12-22 this line read "#359 stays open until #365 lands. Nothing
here is deployed or runtime-verified." #365 closed on 2026-12-19.*
**Related:** [ADR-0001](0001-project-scoped-coder.md),
[ADR-0008](0008-persona-runtime-isolation.md),
[#343](https://github.com/jimbobsyouruncle/haven/issues/343),
[#198](https://github.com/jimbobsyouruncle/haven/issues/198) and
[SECURITY.md](../../../SECURITY.md#the-pre_tool_call-secret-guard).

## Current decision (2026-12-18): option B

The [#365 inventory](../hermes-profile-write-inventory.md) found two things
that the 2026-12-17 decision did not know:

- The `default` profile's home is the `hermes_data` bind-mount root. Option A
  cannot make that root non-writable to the runtime without moving
  `HERMES_HOME`, and a root-owned `config.yaml` makes every in-app settings
  write fail.
- The pinned Hermes has a root-owned configuration layer ("managed scope",
  `/etc/hermes/config.yaml` and `/etc/hermes/.env`). It applies to every
  profile, wins per leaf over the profile's own config, and is stripped from
  user saves. The reason for rejecting option B below no longer holds.

The owner approved option B in
[#392](https://github.com/jimbobsyouruncle/haven/issues/392):

1. The guard ships in the Hermes image, root-owned and read-only, outside
   `hermes_data` (for example `/opt/haven/agent-hooks/secret-guard.py`).
2. `/etc/hermes/config.yaml` ships in the image, root-owned. It declares
   `hooks.pre_tool_call` with the guard, `matcher: '.*'`,
   `fail_closed: true` and `timeout: 10`. No new mount is added.
3. Hook consent for the guard is pinned in the same layer, so it does not
   depend on any file the runtime uid can write. This also auto-accepts hooks
   the runtime adds to its own config. Those run as the runtime uid, which
   already controls them, so this grants no new privilege. The owner accepted
   this trade-off with the approval.
4. `/etc/hermes/.env` pins the process settings that affect hook and
   managed-layer loading.
5. A managed `hooks.pre_tool_call` list replaces each profile's own list, so
   any other `pre_tool_call` hook Haven needs is declared there too.
6. Option C is adapted to the layer. Doctor and deploy check that
   `/etc/hermes` and the guard are root-owned with tracked hashes, that the
   managed config parses (the layer fails open on a parse error), and that
   `hermes config get hooks.pre_tool_call` returns the managed entry for every
   profile, `default` included. Drift still fails and is never auto-repaired.
7. Migration and rollback: `install.sh` stops placing and declaring the
   per-profile guard. The old `profiles/<p>/agent-hooks/` copies are left in
   place (the owner chose not to delete them automatically as root): they are
   inert under the layer, and redeploying the previous image remains a
   rollback. Changing the guard means rebuilding the image.
8. The layer applies to every persona runtime built from the same image
   (ADR-0008).

**Gate before implementation:** a scratch-container run from the pinned image,
with synthetic profiles only, must show that the gateway and the WebUI both
register and enforce a guard declared only in `/etc/hermes`. If either does
not, stop and return to the owner before implementing.

**Implementation notes (#365 PR). History: written before the deploy; see the [status section](#implementation-status-2026-12-22-556).**
Within the decision above: the guard runs as
`/usr/local/bin/python3 -I /opt/haven/agent-hooks/secret-guard.py`, so values
in a profile `.env` cannot change the interpreter or its imports; a Haven
patch fixes the managed directory at `/etc/hermes`, so no environment variable
selects or disables it; `/etc/hermes/.env` pins `HERMES_SAFE_MODE=0` and empty
dynamic-loader variables. The image build fails unless the runtime uid gets
the managed entry and consent in a `default` and a named profile. Detection
(item 6), migration (item 7) and remediation are in
[SECURITY.md](../../../SECURITY.md#the-pre_tool_call-secret-guard) and
[Troubleshooting](../../TROUBLESHOOTING.md#secret-guard-integrity-drift).

The sections below record the 2026-12-17 decision. Its option A text is
superseded by this section and is history; option C still applies. The accepted
risk applied "until #365 ships", and #365 shipped on 2026-12-19; the residual
risk the owner accepted when publishing option B is in the status section.

## Context

`hermes/agent-hooks/secret-guard.py` is the `pre_tool_call` hook that checks
each Hermes tool call before it runs. `install.sh` installs it at
`profiles/<p>/agent-hooks/secret-guard.py`, root-owned `0755` in a root-owned
`0755` directory, so the runtime uid (HAVEN_UID) can run the guard but not
replace it. It is then declared in `profiles/<p>/config.yaml`.

That intent does not hold. The runtime uid owns `hermes_data/`, `profiles/`,
`profiles/<p>/` and `config.yaml`, which leaves two routes:

1. **Rename.** On Linux, renaming a directory within the same parent needs
   write permission on the parent only, not on the directory being moved. The
   runtime can move `agent-hooks/` aside and create its own guard in its place.
2. **Declaration.** The runtime can edit `config.yaml` to remove or weaken
   `hooks.pre_tool_call`.

Hermes skips a hook that is undeclared or changed instead of blocking. Either
route turns the guard off. A model manipulated by prompt injection, with file
tools, could disable its own secret guard. This is reasoned from kernel rename
semantics and file ownership. It has not been shown on a host, because that
needs root.

## Decision

### Target fix: option A, root-owned profile tree (#365) — superseded 2026-12-18

- Every directory on the path from the `hermes_data` bind-mount root to
  `agent-hooks/secret-guard.py` and to `config.yaml` must be non-writable by
  the runtime uid. A root-owned `profiles/<p>/` is not enough while the runtime
  still owns `profiles/` or `hermes_data/`, because it could rename the parent
  instead.
- Every path the runtime writes moves into HAVEN_UID-owned subdirectories. The
  first deliverable of #365 is an inventory of what Hermes writes per profile,
  pinned to the Hermes image it applies to, taken from fixtures and never from
  live data.
- Once `config.yaml` is root-owned, `install.sh` declares the hook as root,
  either through the host CLI or with `docker exec -u 0`. Any in-app settings
  write that Hermes needs must be handled or declined explicitly.
- `backup/restore.sh` reproduces the layout. Doctor's ownership count (#343)
  and the integrity check below are updated to match. The layout applies to
  every persona runtime under ADR-0008.
- (Superseded 2026-12-18, see [Current decision](#current-decision-2026-12-18-option-b).)
  Option B (a guard and a declaration layer outside the runtime's tree) was
  not chosen: Hermes has no known root-owned declaration layer.

### Interim control: option C, detect drift and fail (#359)

`scripts/lib/secret-guard-integrity.sh` is one read-only check, shared by
`doctor.sh` and `install.sh`. For every profile that `install.sh` would
handle, it checks the following:

- `profiles/`, `profiles/<p>/`, `agent-hooks/` and the guard are not symlinks.
- `agent-hooks/` is a directory and the guard is a regular file. Both are
  owned by uid 0 with mode exactly `0755`.
- The guard's SHA-256 equals the tracked `hermes/agent-hooks/secret-guard.py`.
- `hooks.pre_tool_call`, read through the supported `hermes config get` over
  the same transports as the installer, holds the exact entry the installer
  writes: the container command, `matcher: '.*'` and `fail_closed: true`,
  with a numeric `timeout` of at least 10 (the installer writes 10, and the
  owner may raise it).

Results and where they appear:

- **Doctor** prints one line for this check, separate from the hermes_data
  ownership count. Drift is a FAIL that names each profile and reason. A check
  that could not decide (no Hermes CLI transport, an unreadable tree, no
  profiles) is a WARN and never a PASS.
- **Deploy.** `install.sh` STEP 9a-4 runs the check after the stack starts. It
  records `secret_guard_integrity_ok`, `_failed` or `_unverified` and warns on
  drift. It never repairs and never aborts in place, so the later steps,
  including the sandbox firewall, still run. The deploy fails because
  `scripts/deploy-remote.sh` runs doctor, which fails on drift.
- **Never auto-repaired.** Drift may be evidence of a compromised runtime, so
  the owner investigates before restoring.

The installer also refuses to write the guard through a symlink at
`profiles/`, `profiles/<p>/`, `agent-hooks/` or the guard file. Otherwise the
runtime could point root's write somewhere else.

### Accepted risk

Until #365 ships, the owner accepts the following:

- The runtime uid can still disable its own guard. Option C only detects this
  when doctor or a deploy runs. A runtime that disables the guard, acts and
  restores it between two checks is not seen.
- The installer's symlink refusal is check-then-write. A runtime that wins the
  race between the check and the write is not prevented, although the next
  integrity check reports the resulting drift.
- Hermes's consent allowlist and any hook layer other than the profile's
  `hooks.pre_tool_call` are not checked.

This acceptance is bounded and is not a claim that the guard is secure (see
#198). It ends when #365 lands. Mandatory security controls are unchanged.

## Consequences and verification

- A host whose guard was never installed or declared in some profile (for
  example an unexpected config shape) now fails doctor and the deploy until
  the owner fixes it. Remediation is in
  [Troubleshooting](../../TROUBLESHOOTING.md#secret-guard-integrity-drift).
- Offline evidence: `scripts/test-secret-guard.sh` covers every drift route,
  the unverified paths, the doctor and deploy wrappers, and the symlink
  refusal. The fixture cannot chown to root, so the owner check runs against
  an injected expected uid.
- Required later: doctor output from the Jarvis host after the owner-merged
  deploy, showing the PASS line or the drift that needs fixing. For #365
  (option B): the scratch-container gate above, then a root-backed fixture
  showing that the runtime uid cannot replace the guard or change its managed
  declaration or consent, and that every profile, `default` included,
  reports the managed entry.

## Implementation status (2026-12-22, #556)

Facts only; no decision above changes.

| Stage | What is true |
| --- | --- |
| Implemented (source, merged) | Option B: PR #405 (merged 2026-12-19, `47b49eb`) ships the guard root-owned in the Hermes image, declares it fail-closed with its consent in `/etc/hermes`, and adds the shared read-only check (`scripts/lib/secret-guard-integrity.sh`) to `doctor.sh` and the `install.sh` deploy. Option C (#359) is the detection part and is deployed. Legacy per-profile `agent-hooks/` copies are left in place and inert, at the owner's request (not removed by `install.sh`). |
| Deployed | Yes: #365 closed 2026-12-19 after the deploy. |
| Verified | PR #405 recorded an image build with the in-build checks passing, and a scratch container (synthetic profiles, no network): the WebUI registers the managed guard, dispatch blocks a secret read in `default` and in a named profile with a clean and a hostile `.env`, and the gateway logs the registered fail-closed hook. On Jarvis, `doctor.sh` on 2026-12-19 reported 108 passed, 0 warnings, 0 failures, with the guard in force from the image layer in 6 profiles and the WebUI agent guard matching the tracked patch ([#365](https://github.com/jimbobsyouruncle/haven/issues/365)). |
| Unproven | The scratch-container gate recorded on #365 on 2026-12-18 was **NOT PASSED** for some required cases (details withheld there) and no later gate result is recorded on #365; PR #405 states its own scratch evidence. Not run according to those records: a model-driven gateway turn on a named profile, the maintainers' private extra checks, and a persona-runtime check. The residual risk the owner accepted when publishing (PR #405): the profile `.env` still loads into the process environment unfiltered and only the known vectors are closed, so the patch must be rechecked on every Hermes pin bump (the build fails if it stops applying). `doctor.sh` is diagnostics, not assurance (#198). |
