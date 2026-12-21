# ADR-0004 — GitHub epics and agent governance

**Status:** Approved by the owner, 2026-12-21, with an amendment (see [Amendment 2026-12-21](#amendment-2026-12-21-agent-ready-issues-and-auto-merge)). The amendment supersedes the original text where they differ. (Earlier status: proposed; no autonomous GitHub mutation authorized.)

## Context and proposed decision

Use GitHub Issues/Projects as the canonical cross-repository backlog. Epics have child issues, dependencies, acceptance criteria, owners and evidence. The Review Agent conducts authorized read-only reviews; the Architecture Agent defines scoped interfaces and acceptance criteria; the Coordinator tracks authorized work. The Implementation Agent follows the [canonical root workflow](../../../AGENTS.md#standard-development-workflow): explicit bounded implementation authorization covers implementation, testing, draft PR creation, CI remediation and review readiness, subject to mandatory owner decisions for consequential security risks before PR creation. Implementation Cards apply to recommendations or missing authorization, not as a repeated approval gate. Only the Human Owner merges; no agent may merge, enable auto-merge, bypass branch protection or delegate merge authority. A proposed backlog-management persona requires least-privilege authorization and cannot deploy, access secrets or self-escalate.

The backlog design remains proposed. Development behavior is governed by root AGENTS.md, independently of harness or model, including multi-model harnesses. The local `haven` launcher supplies standardized modes and prompts outside the repository; it does not override that policy.

`haven new-epic` proposes ranked, deduplicated candidate epics and child issues, without creating them. `haven next` checks closure eligibility before recommending the next issue. Closure requires all required child issues resolved and epic acceptance gates evidenced, with owner-approved deferrals tracked separately. Backlog creation, issue updates and closure need explicit approval; ordinary implementation PR operations are covered by bounded implementation authorization under root policy.

## Tradeoffs and verification

Automatic creation/closure is faster but risks duplicates and skipped owner gates. Review live issues, PRs, check results and both repositories where authorized. Passing CI is not proof of unexecuted production checks.

## Amendment 2026-12-18: PR update train token (#387)

The owner approved one scoped exception for `.github/workflows/pr-update-train.yml`. The workflow may use an owner fine-grained PAT, `PR_UPDATE_TOKEN`, limited to this repository, with an expiry and only **Contents: write** and **Pull requests: write** (no **Workflows**). The token lives only in the `pr-update-train` environment, whose deployment branches are limited to `main`. The workflow has no pull request trigger and runs no PR code.

The workflow only updates PR branches and labels or comments on conflicts. It never merges, enables auto-merge or bypasses branch protection. The token is not merge authority: only the Human Owner enables auto-merge or merges. Any other use of the token, or wider permissions, needs a new owner decision. Deleting the secret or environment turns the workflow off. See the [CI guide](../../../.github/CICD.md#pr-update-train).

## Amendment 2026-12-21: agent-ready issues and auto-merge

The owner approved this ADR with the following amendment. It supersedes the sentence above that says "no agent may merge, enable auto-merge, bypass branch protection or delegate merge authority" and the sentence in the 2026-12-18 amendment that says "only the Human Owner enables auto-merge or merges". An agent still never merges a PR directly, bypasses branch protection or delegates merge authority, and the PR update train token still carries no merge authority. Agents may enable auto-merge only as the root [AGENTS.md "Agent-ready issues and auto-merge"](../../../AGENTS.md#agent-ready-issues-and-auto-merge) section allows. That section is authoritative; its conditions are copied here and must change together.

- **Authorization.** Only the owner adds the `agent-ready` label. Agents never add it, and never add it back after removing it. The label authorizes bounded implementation of that issue only: not operations, other repositories, policy exceptions or scope the issue does not describe.
- **Enable auto-merge** (merge commit) only when all of these hold: the PR was marked ready under automatic readiness; every required check passes on the current head; no pre-PR security escalation was raised for this PR; and the PR does not change AGENTS.md, branch protection, required checks or the security gate workflows.
- **Escalated PRs wait for the owner.** A PR that hit the security escalation stays draft until the owner decides. After the decision the owner merges it. Agents never enable auto-merge on it.
- **Failed deploys.** Every merge to `main` deploys to the host. Before enabling auto-merge, read the latest Deploy Control Plane run on `main`. Enable none while it is running or has failed.
- **Closing issues.** After the merge, an agent may close an issue only when every acceptance criterion is verified by tests or CI. Epics are closed only by the owner.

An auto-merge enabled this way counts as owner merge, because the owner's `agent-ready` label authorized it.

Owner-set limits that this amendment adds to the AGENTS.md conditions: an agent does not enable auto-merge on a PR that changes any ADR (so ADR amendments, including this one, stay owner-merge) or that changes any workflow, including `validate.yml`. Escalated PRs, ADR amendments and workflow changes stay owner-merge. AGENTS.md's wording of the list of excluded changes is narrower ("this file, branch protection, required checks or the security gate workflows"). Until AGENTS.md carries the ADR and workflow limits, orchestrators apply both.
