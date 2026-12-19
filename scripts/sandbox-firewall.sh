#!/usr/bin/env bash
set -Eeuo pipefail

# ---------------------------------------------------------------------------
# FILE: scripts/sandbox-firewall.sh
# PURPOSE (plain English):
#   Keeps the agent sandbox ports closed to the LAN and the tailnet while
#   leaving every control path the stack actually uses open.
#
#   THE TOPOLOGY. The stack runs on the Docker network `haven`, which shows up
#   on the host as a bridge interface `br-<first 12 hex of the network id>`.
#   Anything started on the default bridge `docker0` -- the legacy OpenHands
#   sandboxes ran there -- is treated as an untrusted sandbox.
#
#   RETIRED (ADR-0012, #292). The legacy OpenHands app (haven-openhands) and
#   its internal `haven-coder` network are retired. The two ACCEPT families
#   that served it -- app -> sandbox control ports and sandbox -> app TCP 3000
#   -- are no longer part of the policy, and `apply` deletes them, along with
#   the DROP of a stack bridge whose interface no longer exists (see
#   remove_retired_rules). Nothing else is ever deleted that way.
#
#   THE PATHS THAT MUST WORK:
#     1. sandbox -> resolver: UDP/53 and TCP/53 from docker0. This ACCEPT must
#        sit ABOVE the CIDR DROPs: the resolver's answer arrives from an address
#        inside the dropped RFC1918 space, so a later DROP would swallow it and
#        the sandbox would lose DNS.
#     2. sandbox -> internet: the model endpoint, git and package mirrors. This
#        egress is DELIBERATELY PERMITTED. It is required, not an oversight:
#        without it a sandbox boots, reaches READY, then records
#        `prompt_tokens: 0` with no actions.
#     3. the stateful return path for all of the above.
#
#   THE PATHS THAT MUST NOT WORK:
#     * LAN and tailnet clients reaching a sandbox port (the inbound drop into
#       docker0, unchanged).
#     * a sandbox pivoting onto the stack networks.
#     * a sandbox reaching the LAN or the tailnet, closed explicitly by
#       destination rather than as a side effect of the stack drops.
#
#   LOOPBACK IS UNTOUCHED. No owned rule matches `-o lo`, and the only rule
#   without a positive `-i` match carries `! -i lo`.
#
#   IDEMPOTENT, AND IT NEVER TOUCHES A FOREIGN RULE. Each rule this script owns
#   carries the comment tag below. Before inserting, the script checks for the
#   exact rule with `-C`; if it is already there, nothing is added. A rule
#   inserted by Docker, by another tool, or by hand is left byte-untouched: the
#   only rules the script ever deletes are ones the current RULES set itself
#   generates (only on the repair path below) and the exact shapes the retired
#   OpenHands policy generated (remove_retired_rules). There is no flush and no
#   chain removal anywhere.
#
#   PARTIAL STATE IS REPAIRED, NOT PATCHED OVER. A chain may hold some, but not
#   all, of the owned rules: an interrupted apply, a hand-edit, or a release
#   whose rule set changed. Prepending only the missing rules would put each at
#   the head of the chain, so a missing DROP could land above the DNS ACCEPTs.
#   When the script sees that state it deletes every owned rule and applies the
#   whole set again through the same bottom-up path a fresh host uses, which is
#   what reproduces the written order. Owned rules only: a tagged rule outside
#   the current policy is never deleted, and is reported instead.
#
#   ORDERING. Every owned ACCEPT is kept strictly above every owned DROP, so no
#   drop can swallow an accepted path. That matters most for the DNS ACCEPT: its
#   answer comes back from inside the dropped RFC1918 space. Rules are prepended,
#   which also keeps them above a foreign `-j RETURN`. After applying, the script
#   reads DOCKER-USER back and exits non-zero if that invariant does not hold.
#
#   DEGRADED PATHS. A missing `docker`, or a network whose id cannot be read,
#   skips that network's bridge rules with a warning naming the network, and
#   still exits 0: this script must never block a boot.
#
#   PERSISTENCE. This script is not persistent on its own. It is applied by the
#   privileged deploy path (install.sh and scripts/deploy-remote.sh) after the
#   compose stack is up, and re-applied on every boot by the enabled unit
#   deploy/haven-firewall.service.
#
# USAGE:
#   ./scripts/sandbox-firewall.sh {apply|check}
#
#   Run as root. `apply` adds/repairs rules; `check` only reads the chain and
#   discovers bridges. check exits 1 for policy drift, 6 when unavailable.
#   Both modes use the same policy; neither changes a foreign rule.
#
# EXIT CODES:
#   0  rules present (some added, repaired, or all already present)
#   1  apply: ordering self-check failed; check: policy drift detected
#   2  bad usage
#   3  iptables is not installed
#   4  the DOCKER-USER chain does not exist (Docker is not up yet)
#   5  iptables refused an insert, or a repair could not complete a delete
#   6  check only: chain or complete bridge topology unavailable
# ---------------------------------------------------------------------------

readonly TAG="haven-sandbox-egress"
readonly CHAIN="DOCKER-USER"
readonly IPT_LOCK_WAIT="5"

# The Canvas bridge has a mandatory, separately tagged policy. Keep its
# refusal semantics independent of the legacy sandbox's degraded behavior.
if [[ $# == 1 && ${1:-} =~ ^canvas-(apply|check)$ ]]; then
  exec python3 "$(dirname -- "${BASH_SOURCE[0]}")/canvas-firewall.py" "${BASH_REMATCH[1]}"
fi

# The stack networks a sandbox must never reach. Each resolves to a host bridge
# interface: `br-` + the first 12 hex characters of its network id.
APP_NETWORKS=(haven)
# Older networks stay protected for as long as they exist on the host:
# hybrid-ai and coder-net from before the rename, and haven-coder, the internal
# network of the retired OpenHands runtime (ADR-0012), until install.sh removes
# it.
for legacy_net in hybrid-ai coder-net haven-coder; do
  if docker network inspect -f '{{.Id}}' "$legacy_net" >/dev/null 2>&1; then
    APP_NETWORKS+=("$legacy_net")
  fi
done
readonly APP_NETWORKS

# The retired OpenHands policy (ADR-0012) accepted these ports from each app
# bridge into docker0, and the app's HTTP port from docker0 into each bridge.
# They are kept ONLY to recognise and delete those rules; no rule is built
# from them any more.
readonly RETIRED_SANDBOX_CONTROL_PORTS="8000,8001,8011,8012"
readonly RETIRED_APP_WEB_PORT="3000"

# Where bridge interfaces are listed. Overridable only by the offline harness.
readonly SYSFS_NET="${SANDBOX_FIREWALL_SYSFS_NET:-/sys/class/net}"

# Destinations a sandbox may never reach. The three RFC1918 supernets cover
# docker0, the stack bridges, the LAN and any operator subnet; 100.64.0.0/10 is
# the Tailscale/CGNAT range, i.e. the tailnet. Everything else -- the model
# endpoint, GitHub, package mirrors -- is deliberately allowed.
readonly SANDBOX_BLOCKED_DESTS=("10.0.0.0/8" "172.16.0.0/12" "192.168.0.0/16" "100.64.0.0/10")

usage() {
  printf 'usage: %s {apply|check}\n' "${0##*/}" >&2
}

if [[ "${1:-}" != "apply" && "${1:-}" != "check" ]]; then
  usage
  exit 2
fi
if [[ $# -ne 1 ]]; then
  usage
  exit 2
fi

readonly MODE="$1"
unavailable() {
  printf 'sandbox-firewall: %s\n' "$1" >&2
  if [[ "$MODE" == "check" ]]; then exit 6; fi
  exit "$2"
}

if ! command -v iptables >/dev/null 2>&1; then
  unavailable "iptables not installed" 3
fi

IPT=(iptables -w "$IPT_LOCK_WAIT")
if ! INITIAL_LISTING="$("${IPT[@]}" -S "$CHAIN" 2>/dev/null)"; then
  unavailable "cannot read $CHAIN (needs root, or Docker is not up); DOCKER-USER chain does not exist or is unreadable" 4
fi
if [[ "$MODE" == "check" && "$INITIAL_LISTING" != "-N $CHAIN" && "$INITIAL_LISTING" != "-N $CHAIN"$'\n'* ]]; then
  unavailable "empty or unexpected $CHAIN listing" 4
fi

# -- Bridge discovery -------------------------------------------------------
# A degraded resolution is a warning, never a failure: the rest of the rules
# are still worth installing, and a boot must not stop here.
resolve_bridge() { # network-name -> bridge interface on stdout, non-zero if unknown
  local net="$1" id
  id="$(docker network inspect -f '{{.Id}}' "$net" 2>/dev/null)" || return 1
  [[ -n "$id" ]] || return 1
  printf 'br-%s\n' "${id:0:12}"
}

BRIDGES=()
DISCOVERY_INCOMPLETE=0
for net in "${APP_NETWORKS[@]}"; do
  if ! command -v docker >/dev/null 2>&1; then
    printf 'sandbox-firewall: docker is not installed; skipping the bridge rules for network %s.\n' "$net" >&2
    DISCOVERY_INCOMPLETE=1
    continue
  fi
  br="$(resolve_bridge "$net" || true)"
  if [[ -z "$br" ]]; then
    printf 'sandbox-firewall: could not resolve network %s; skipping its bridge rules.\n' "$net" >&2
    DISCOVERY_INCOMPLETE=1
    continue
  fi
  BRIDGES+=("$br")
done

# -- Rule set, top to bottom ------------------------------------------------
# The stateful ACCEPT is first: it is the return path for every accepted flow.
RULES=("-m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment $TAG -j ACCEPT")

# Sandbox -> resolver, port 53, both protocols. This must sit ABOVE the CIDR
# DROPs below: the resolver's answer arrives from an address inside the dropped
# RFC1918 space, so a later DROP would swallow it. The exception is deliberately
# port-scoped, not destination-scoped: a sandbox can reach any resolver on
# port 53. That is the accepted residual.
RULES+=("-i docker0 -p udp --dport 53 -m comment --comment $TAG -j ACCEPT")
RULES+=("-i docker0 -p tcp --dport 53 -m comment --comment $TAG -j ACCEPT")

# Stack containment: one drop per stack bridge. A blanket `! -o docker0` would
# also cut the sandbox off from the internet, which agents require.
for br in "${BRIDGES[@]}"; do
  RULES+=("-i docker0 -o $br -m comment --comment $TAG -j DROP")
done

# Sandbox -> LAN and sandbox -> tailnet, closed explicitly.
for dest in "${SANDBOX_BLOCKED_DESTS[@]}"; do
  RULES+=("-i docker0 -d $dest -m comment --comment $TAG -j DROP")
done

# Inbound into docker0 from anywhere but loopback. `-i docker0` cannot be added
# as a second negative interface match (iptables allows one -i), and docker0 to
# docker0 is not a routable path, so `! -i lo` is the whole guard.
RULES+=("! -i lo -o docker0 -m comment --comment $TAG -j DROP")

# -- Rule identity ----------------------------------------------------------
# The set this script owns is exactly RULES, and nothing else. A chain rule is
# recognised as ours by normalising it into the form a chain listing prints and
# comparing that with the same normalisation of a RULES member. The apply path
# uses the test to skip a rule that is already there; the repair path uses the
# same test to decide which rules it may remove, so it can never reach past the
# owned set.
#
# Spelled in two pieces: it is text in a message, not an invocation, and the
# static check that every iptables call carries the lock wait must keep matching
# only real calls.
readonly INSPECT_CMD="iptables"" -S"

# The chain listing does not echo the text that built a rule. It drops the
# module implied by -p (unless a multiport match is present), orders -s and -d
# before -i and -o, and sorts comma-separated matches such as --ctstate. So
# compare rules in that common form: one unit per option-and-value pair, the
# units sorted, so the comparison is on whole tokens and a rule with a different
# port, protocol or destination can never be mistaken for one of ours.
normalise_rule() { # rule text -> canonical form on stdout
  local text="$1"
  local -a tok=()
  local -a units=()
  local -a parts=()
  local i=0 n=0 neg="" opt="" val="" unit="" key="" j=0 m=0
  read -r -a tok <<< "$text"
  n=${#tok[@]}
  while (( i < n )); do
    opt="${tok[i]}"
    if [[ "$opt" == "!" ]]; then
      neg="! "
      i=$(( i + 1 ))
      continue
    fi
    val=""
    if (( i + 1 < n )) && [[ "${tok[i + 1]}" != -* && "${tok[i + 1]}" != "!" ]]; then
      val="${tok[i + 1]}"
      i=$(( i + 1 ))
    fi
    i=$(( i + 1 ))
    # The protocol module carries no match of its own: -p tcp is printed with
    # -m tcp unless a multiport match is already there. Drop it on both sides.
    if [[ "$opt" == "-m" && ( "$val" == "tcp" || "$val" == "udp" ) ]]; then
      neg=""
      continue
    fi
    if [[ "$opt" == "--comment" && "$val" == "\"$TAG\"" ]]; then
      val="$TAG"
    fi
    if [[ "$val" == *,* ]]; then
      IFS=, read -r -a parts <<< "$val"
      for (( j = 1; j < ${#parts[@]}; j++ )); do
        key="${parts[j]}"
        m=$(( j - 1 ))
        while (( m >= 0 )) && [[ "${parts[m]}" > "$key" ]]; do
          parts[m + 1]="${parts[m]}"
          m=$(( m - 1 ))
        done
        parts[m + 1]="$key"
      done
      val="${parts[*]}"
    fi
    if [[ -n "$val" ]]; then
      unit="$neg$opt $val"
    else
      unit="$neg$opt"
    fi
    neg=""
    # Insertion sort, so the comparison does not depend on option order.
    m=${#units[@]}
    while (( m > 0 )) && [[ "${units[m - 1]}" > "$unit" ]]; do
      units[m]="${units[m - 1]}"
      m=$(( m - 1 ))
    done
    units[m]="$unit"
  done
  (( ${#units[@]} > 0 )) || return 0
  unit=""
  for key in "${units[@]}"; do
    unit="${unit:+$unit|}$key"
  done
  printf '%s\n' "$unit"
}

OWNED=()
for own in "${RULES[@]}"; do
  OWNED+=("$(normalise_rule "$own")")
done

is_owned() { # rule-line with the "-A CHAIN " prefix already stripped
  local candidate
  candidate="$(normalise_rule "$1")"
  local own
  for own in "${OWNED[@]}"; do
    [[ "$candidate" == "$own" ]] && return 0
  done
  return 1
}

# -- Read-only policy validation --------------------------------------------
# Uses the same generated RULES and normalisation as apply. Never executes -C,
# -I or -D. Unknown/foreign rules before the policy ends could short-circuit
# first-match evaluation, so report them conservatively rather than infer safety.
if [[ "$MODE" == "check" ]]; then
  (( DISCOVERY_INCOMPLETE == 0 )) || unavailable "cannot resolve all stack bridges; policy not verified" 4
  seen=()
  for own in "${OWNED[@]}"; do seen+=(0); done
  drift=0
  first_drop=0
  foreign_before=0
  while IFS= read -r line; do
    [[ "$line" == "-N $CHAIN" ]] && continue
    if [[ "$line" != "-A $CHAIN "* ]]; then
      unavailable "unexpected $CHAIN listing" 4
    fi
    body="${line#"-A $CHAIN "}"
    candidate="$(normalise_rule "$body")"
    match=-1
    for idx in "${!OWNED[@]}"; do
      if [[ "$candidate" == "${OWNED[idx]}" ]]; then match=$idx; break; fi
    done
    if (( match < 0 )); then
      foreign_before=1
      if [[ "$body" == *"$TAG"* ]]; then
        printf 'out-of-policy tagged rule: %s\n' "$body"
        drift=1
      fi
      continue
    fi
    if (( foreign_before )); then
      printf 'ordering: foreign rule precedes current policy rule: %s\n' "$body"
      drift=1
    fi
    seen[match]=$(( seen[match] + 1 ))
    if [[ "$body" == *"-j DROP"* ]]; then
      first_drop=1
    elif (( first_drop )); then
      printf 'ordering: ACCEPT below DROP: %s\n' "$body"
      drift=1
    fi
  done <<< "$INITIAL_LISTING"
  for idx in "${!RULES[@]}"; do
    if (( seen[idx] == 0 )); then
      printf 'missing rule: %s\n' "${RULES[idx]}"
      drift=1
    elif (( seen[idx] > 1 )); then
      printf 'duplicate rule: %s\n' "${RULES[idx]}"
      drift=1
    fi
  done
  (( drift == 0 )) || exit 1
  printf '%s: all %d current policy rules present; ACCEPTs precede DROPs and policy precedes foreign rules\n' "$CHAIN" "${#RULES[@]}"
  exit 0
fi

# -- Apply ------------------------------------------------------------------
added=0
present=0

apply_rule() {
  local -a rule=("$@")
  if "${IPT[@]}" -C "$CHAIN" "${rule[@]}" >/dev/null 2>&1; then
    present=$(( present + 1 ))
    return 0
  fi
  if ! "${IPT[@]}" -I "$CHAIN" 1 "${rule[@]}" >/dev/null; then
    printf 'sandbox-firewall: iptables refused to insert a rule into %s.\n' "$CHAIN" >&2
    exit 5
  fi
  added=$(( added + 1 ))
}

# The chain as it stands now, printed in the listing form. The listing does not
# echo the text that built a rule, so every comparison below goes through the
# same normalisation the identity test uses.
listing="$("${IPT[@]}" -S "$CHAIN" 2>/dev/null || true)"
line_prefix="-A $CHAIN "

# -- Retired OpenHands rules (ADR-0012) -------------------------------------
# Delete exactly the rule shapes the retired policy generated, and nothing else:
#   * the app -> sandbox control-port ACCEPT and the sandbox -> app TCP 3000
#     ACCEPT, on any bridge. Removing an ACCEPT only narrows what is allowed.
#   * the per-bridge DROP of a bridge that is no longer protected, only when
#     every protected network resolved AND that bridge interface no longer
#     exists on the host, so a protected or still-present bridge never loses
#     its DROP.
# A rule the current policy owns is never deleted here. Foreign rules, and
# tagged rules of any other shape, stay untouched and are reported as before.
remove_retired_rules() {
  local br known retired=() rule_text
  local -a rule
  local removed=0
  for br in $(printf '%s\n' "$listing" | grep -F -- "$TAG" | grep -oE 'br-[0-9a-f]{12}' | LC_ALL=C sort -u); do
    retired+=("-i $br -o docker0 -p tcp -m multiport --dports $RETIRED_SANDBOX_CONTROL_PORTS -m comment --comment $TAG -j ACCEPT")
    retired+=("-i docker0 -o $br -p tcp --dport $RETIRED_APP_WEB_PORT -m comment --comment $TAG -j ACCEPT")
    (( DISCOVERY_INCOMPLETE == 0 )) || continue
    for known in "${BRIDGES[@]}"; do
      [[ "$known" == "$br" ]] && continue 2
    done
    [[ -e "$SYSFS_NET/$br" ]] && continue
    retired+=("-i docker0 -o $br -m comment --comment $TAG -j DROP")
  done
  for rule_text in "${retired[@]}"; do
    is_owned "$rule_text" && continue
    read -r -a rule <<< "$rule_text"
    while "${IPT[@]}" -C "$CHAIN" "${rule[@]}" >/dev/null 2>&1; do
      if ! "${IPT[@]}" -D "$CHAIN" "${rule[@]}" >/dev/null; then
        printf 'sandbox-firewall: iptables refused to delete a retired rule from %s.\n' "$CHAIN" >&2
        exit 5
      fi
      removed=$(( removed + 1 ))
    done
  done
  if (( removed > 0 )); then
    printf 'sandbox-firewall: removed %d retired OpenHands rule(s) (ADR-0012).\n' "$removed"
    listing="$("${IPT[@]}" -S "$CHAIN" 2>/dev/null || true)"
  fi
}
remove_retired_rules

owned_present=0
while IFS= read -r line; do
  [[ "$line" == "$line_prefix"* ]] || continue
  body="${line#"$line_prefix"}"
  [[ "$body" == *"$TAG"* ]] || continue
  is_owned "$body" || continue
  owned_present=$(( owned_present + 1 ))
done <<< "$listing"

# The owned set is incomplete exactly when the chain holds fewer owned rules
# than RULES generates. A tagged rule the identity test rejects is not counted,
# so an out-of-policy rule can neither trigger a repair nor hide one.
owned_missing=0
if (( owned_present < ${#OWNED[@]} )); then
  owned_missing=1
fi

# A chain that holds some, but not all, of the owned rules is a partially
# applied host: an interrupted run, a hand-edit, or a release whose rule set
# changed. Prepending the missing rules one by one would put each at the head
# of the chain, so a missing DROP can land above the DNS ACCEPTs and the
# ordering self-check then fails on every deploy. Delete every owned rule and
# re-apply the whole set through the bottom-up path below, which is the only
# thing that reproduces the written order.
#
# The delete is scoped by the identity test: it removes a rule only when that
# rule is one RULES generates. A tagged rule from an older release is not owned,
# so it is left in place and reported by the self-check below, exactly as before.
if (( owned_missing && owned_present > 0 )); then
  printf 'sandbox-firewall: %s holds %d of %d owned rules; re-applying the full set to restore the written order.\n' \
    "$CHAIN" "$owned_present" "${#OWNED[@]}"
  # Bottom-up, so deleting at position 1 never shifts a rule still to come.
  for (( idx = ${#RULES[@]} - 1; idx >= 0; idx-- )); do
    read -r -a rule <<< "${RULES[idx]}"
    while "${IPT[@]}" -C "$CHAIN" "${rule[@]}" >/dev/null 2>&1; do
      if ! "${IPT[@]}" -D "$CHAIN" "${rule[@]}" >/dev/null; then
        printf 'sandbox-firewall: iptables refused to delete an owned rule from %s.\n' "$CHAIN" >&2
        exit 5
      fi
    done
  done
fi

# Insert bottom-up, so the chain ends in the order RULES was written.
for (( idx = ${#RULES[@]} - 1; idx >= 0; idx-- )); do
  read -r -a rule <<< "${RULES[idx]}"
  apply_rule "${rule[@]}"
done

# -- Ordering self-check ----------------------------------------------------
# Read the chain back: no ACCEPT may sit below a DROP, because a drop above an
# accept silently swallows the path the accept was there to open. Only rules in
# the current set count: a tagged rule outside the current policy is not ours to
# judge and is never deleted, so it is reported for inspection instead of
# failing every boot. The listing read above predates the apply, so re-read it.
listing="$("${IPT[@]}" -S "$CHAIN" 2>/dev/null || true)"
pos=0
first_drop=0
last_accept=0
while IFS= read -r line; do
  pos=$(( pos + 1 ))
  [[ "$line" == *"$TAG"* ]] || continue
  body="${line#"$line_prefix"}"
  if ! is_owned "$body"; then
    printf 'sandbox-firewall: note: a rule tagged %s in %s is not part of the current policy (an older release, or a listing normalisation difference); this script never deletes it, so do not delete it by hand: inspect with "%s %s" and raise it as an item: %s\n' \
      "$TAG" "$CHAIN" "$INSPECT_CMD" "$CHAIN" "$body"
    continue
  fi
  if [[ "$body" == *"-j ACCEPT"* ]]; then
    last_accept=$pos
  elif [[ "$body" == *"-j DROP"* ]] && (( first_drop == 0 )); then
    first_drop=$pos
  fi
done <<< "$listing"

if (( first_drop > 0 && last_accept > first_drop )); then
  printf 'sandbox-firewall: ordering self-check FAILED: an ACCEPT tagged %s sits at position %d, below a DROP tagged %s at position %d.\n' \
    "$TAG" "$last_accept" "$TAG" "$first_drop" >&2
  exit 1
fi

total=$(( added + present ))
if (( added == 0 )); then
  printf 'sandbox-firewall: unchanged (%d rules already present)\n' "$total"
else
  printf 'sandbox-firewall: added %d rule(s) (%d already present)\n' "$added" "$present"
fi
