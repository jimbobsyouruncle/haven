# ADR-0002 — Persona credentials and legacy migration

**Status:** Approved by the owner, 2026-12-21, in part; the broker, rotation and credential migration are explicitly **not** approved (see [Owner decision 2026-12-21](#owner-decision-2026-12-21)). No live credential operation is approved. (Earlier status: proposed implementation of recorded isolation requirement; no live credential operation approved.)

## Context and proposed decision

Existing Hermes profiles may use profile-local environment credentials. Inventory only **names, scopes, consumers, owners, expiry and dependencies**, never values. Classify CISO, Coder, shared infrastructure and other. Preserve integrations while moving to independent, short-lived, broker-issued persona/task leases, revocation, rotation and recovery. Prefer repo-scoped GitHub App tokens. CISO email uses recipient allowlists; Coder has no CISO email rights. DNS, backup and host-admin keys stay infrastructure-owned.

## Alternatives and tradeoffs

Shared legacy tokens are simple but defeat independent revocation. Immediate rotation without a consumer inventory risks outages. A broker adds availability and recovery requirements.

## Acceptance

Verify actual host profile configuration without disclosing secrets, run negative cross-persona authorization tests, test rotation/rollback and get separate owner approval before any live credential migration.

## Incremental delivery clarification — 2026-11-26

The approved [single-owner persona MVP (#294)](https://github.com/jimbobsyouruncle/haven/issues/294) does **not** require implementing the proposed broker-issued leases or a new secrets system before personas are usable. Use Haven's existing protected configuration/credential delivery mechanisms with distinct persona-scoped credentials and least-privilege grants. The infrastructure's backup, DNS, deploy and host-admin credentials stay outside all agent-accessible persona mounts. Separate personas must never inherit each other's token files, environment or accessible credential paths. Preserve existing working credentials and data rather than rotate or migrate them speculatively; credential migrations/rotation remain separately authorized.

The broker in this ADR remains a **proposal**, not a deployed or prerequisite capability. Test one representative negative cross-persona credential-access case with synthetic secrets. Existing single-owner Haven authentication is allowed for this MVP; this does **not** provide per-human access separation or approve sharing credentials with future users. A later multi-login authorization design must address that independently.

## Owner decision 2026-12-21

**Approved (principle, not implementation):**

- Persona-scoped credentials delivered by Haven's existing protected configuration and credential mechanisms, with least-privilege grants.
- No token files, environment or accessible credential paths shared between personas.
- Backup, DNS, deploy and host-admin credentials never in an agent-accessible persona mount.
- Credential inventory by names, scopes, consumers, owners, expiry and dependencies only, never values.

**Not approved.** Each needs a separate owner decision:

- The broker-issued short-lived persona/task leases proposed above.
- Automatic credential rotation.
- Any live credential migration.

**Approved change, by the owner's merge of the #570 pull request:** [ADR-0014](0014-secret-manager.md) approves automatic rotation in the existing env files and drops the broker. Rotation is approved only as that ADR describes it, and only part 1 is source yet (not deployed or verified). Credential migration stays unapproved, and the broker leases above stay dropped.

The earlier sections of this ADR keep their text as the historical proposal. Where they describe the broker, rotation or migration as the target, read them as unapproved proposals.
