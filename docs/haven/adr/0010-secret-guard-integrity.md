# ADR-0010 — Secret-guard integrity against the Hermes runtime uid

**Status:** Approved by the owner on 2026-12-17 for
[issue #359](https://github.com/jimbobsyouruncle/haven/issues/359). Option A is
the target fix and is tracked in
[issue #365](https://github.com/jimbobsyouruncle/haven/issues/365). Option C is
the interim control. The owner accepted the remaining risk until A ships (see
[Accepted risk](#accepted-risk)). #359 stays open until #365 lands. Nothing
here is deployed or runtime-verified.
**Related:** [ADR-0001](0001-project-scoped-coder.md),
[ADR-0008](0008-persona-runtime-isolation.md),
[#343](https://github.com/jimbobsyouruncle/haven/issues/343),
[#198](https://github.com/jimbobsyouruncle/haven/issues/198) and
[SECURITY.md](../../../SECURITY.md#the-pre_tool_call-secret-guard).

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

### Target fix: option A, root-owned profile tree (#365)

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
- Option B (a guard and a declaration layer outside the runtime's tree) was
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
  deploy, showing the PASS line or the drift that needs fixing. For #365, a
  root-backed fixture that shows the runtime uid can no longer rename or
  replace the guard, edit its declaration, or rename any ancestor.
