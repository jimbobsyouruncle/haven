#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/lib/admin-network.sh
# PURPOSE (plain English):
#   Sourced by install.sh before the `docker compose up` that includes the
#   console overlay (admin/docker-compose.admin.yml). It moves the internal
#   `haven-admin` network to the overlay's pinned subnet without letting
#   Compose recreate it (#484).
#
#   Why: #482 gave the existing network a fixed subnet and put haven-status on
#   it. Compose tried to recreate the network, stopped Caddy, then failed to
#   disconnect haven-status, which was never attached ("not connected to the
#   network"). Doing the removal here, first and by hand, avoids that path.
#
#   Only the network named haven-admin is ever touched. The pinned subnet is
#   read from the overlay, so it has one source. Needs the install.sh helpers
#   event, ok, warn and log.
# ---------------------------------------------------------------------------

# admin_network_pinned_subnet OVERLAY: print the subnet under `admin-net:`.
admin_network_pinned_subnet() {
  awk '
    /^networks:/ { n = 1; next }
    n && /^  admin-net:/ { a = 1; next }
    a && /^  [^ #]/ { a = 0 }
    a && /^[^ #]/ { a = 0 }
    a && /subnet:/ { sub(/.*subnet:[ \t]*/, ""); gsub(/["'"'"' \t]/, ""); print; exit }
  ' "$1"
}

# admin_network_pinned_addrs OVERLAY: print "<container> <ip>" for each service
# the overlay pins on admin-net (#484). Service keys map to container names.
admin_network_pinned_addrs() {
  awk '
    /^services:/ { s = 1; next }
    /^[a-z]/ { s = 0 }
    s && /^  [a-z][a-z-]*:/ { svc = $1; sub(/:$/, "", svc); next }
    s && /^ +ipv4_address:/ { ip = $2; gsub(/["'"'"']/, "", ip)
      c = (svc == "proxy") ? "haven-proxy" : (svc == "status") ? "haven-status" : svc
      print c, ip }
  ' "$1"
}

# admin_network_reconcile OVERLAY: return 0 when the network is absent, already
# correct, or removed; return 1 (after a warn) when it could not be removed.
admin_network_reconcile() {
  local overlay="$1" net=haven-admin want found have raw v6 rest entry esub erange id members pinned stale cname cip expect
  local -a attached=()
  ADMIN_NETWORK_DETACHED=()
  want="$(admin_network_pinned_subnet "$overlay")"
  [[ "$want" =~ ^[0-9.]+/[0-9]+$ ]] || { warn "Cannot read the pinned haven-admin subnet from ${overlay}."; return 1; }

  found="$(docker network ls --filter "name=^${net}\$" --format '{{.Name}}')" || {
    warn "Could not list Docker networks."; return 1; }
  if [[ "$found" != *"$net"* ]]; then
    log "haven-admin network: absent; compose creates it with ${want}."
    event "admin_network_absent"
    return 0
  fi

  # One line: the IPv6 flag, then "subnet|ip_range;" per IPAM entry. Docker may
  # render an unset IPRange as a zero netip.Prefix ("invalid Prefix"), which is
  # truthy in a template, so it is printed unconditionally and normalized here.
  # Correct = IPv4-only, exactly the pinned subnet and no ip_range.
  raw="$(docker network inspect "$net" \
    --format '{{.EnableIPv6}} {{range .IPAM.Config}}{{.Subnet}}|{{.IPRange}};{{end}}')" || {
    warn "Could not inspect the ${net} network."; return 1; }
  v6="${raw%% *}"; rest=""
  [[ "$raw" == *" "* ]] && rest="${raw#* }"
  have="$v6"
  while [[ -n "$rest" ]]; do
    entry="${rest%%;*}"
    [[ "$rest" == *";"* ]] && rest="${rest#*;}" || rest=""
    [[ -n "${entry//[[:space:]]/}" ]] || continue
    esub="${entry%%|*}"; erange="${entry#*|}"
    [[ "$entry" == *"|"* ]] || erange=""
    case "$esub" in ""|"invalid Prefix"|"<nil>") esub="invalid-subnet" ;; esac
    case "$erange" in ""|"invalid Prefix"|"<nil>") erange="" ;; esac
    have+=" ${esub}${erange:++$erange}"
  done
  have="${have%"${have##*[![:space:]]}"}"
  # Members must also sit on their pinned addresses, and no other container may
  # hold one: a recreated network once handed Caddy's .2 to haven-admin (#484).
  members="$(docker network inspect "$net" \
    --format '{{range .Containers}}{{.Name}} {{.IPv4Address}}{{"\n"}}{{end}}')" || {
    warn "Could not list the members of ${net}."; return 1; }
  pinned="$(admin_network_pinned_addrs "$overlay")"
  stale=""
  while read -r cname cip; do
    [[ -n "$cname" ]] || continue
    ADMIN_NETWORK_DETACHED+=("$cname")
    cip="${cip%%/*}"
    expect="$(awk -v n="$cname" '$1 == n { print $2 }' <<< "$pinned")"
    if [[ -n "$expect" && "$expect" != "$cip" ]]; then stale="${cname} on ${cip}, expected ${expect}"
    elif [[ -z "$expect" ]] && awk -v i="$cip" '$2 == i { f = 1 } END { exit !f }' <<< "$pinned"; then
      stale="${cname} holds pinned address ${cip}"
    fi
  done <<< "$members"

  if [[ "$have" == "false ${want}" && -z "$stale" ]]; then
    ok "haven-admin network already uses ${want} with its members on their pinned addresses"
    event "admin_network_ok"
    ADMIN_NETWORK_DETACHED=()
    return 0
  fi

  warn "haven-admin network is stale (ipam '${have}', want ${want}; ${stale:-members ok}): recreating it before compose up (#484)."
  event "admin_network_mismatch" "have=${have// /_}" "want=${want}" "member=${stale// /_}"

  if [[ "$(docker inspect --format '{{.State.Running}}' haven-admin 2>/dev/null || true)" == true ]]; then
    docker stop haven-admin >/dev/null || { warn "Could not stop haven-admin."; return 1; }
    ok "stopped haven-admin"
    event "admin_network_console_stopped"
  fi

  # Only what Docker lists as attached; naming anything else is what failed.
  found="$(docker network inspect "$net" \
    --format '{{range $id, $c := .Containers}}{{$id}} {{end}}')" || {
    warn "Could not list the containers on ${net}."; return 1; }
  read -r -a attached <<< "$found"
  for id in "${attached[@]}"; do
    if docker network disconnect -f "$net" "$id" >/dev/null; then
      ok "disconnected ${id:0:12} from ${net}"
      event "admin_network_disconnected" "container=${id:0:12}"
    else
      warn "Could not disconnect ${id:0:12} from ${net}."
      return 1
    fi
  done

  if ! docker network rm "$net" >/dev/null; then
    warn "Could not remove the ${net} network."
    event "admin_network_remove_failed"
    return 1
  fi
  ok "removed the ${net} network; compose up creates it with ${want}"
  event "admin_network_removed"
}

# admin_network_verify OVERLAY: run after `compose up` on every deploy with the
# console overlay (#484). Compose leaves a running container whose config is
# unchanged off a recreated network, so check each running pinned member (and
# any container the reconcile detached) is on haven-admin at its pinned address.
# A running member that is missing is reattached once with
# `docker network connect --ip`; anything still wrong returns 1. Only the
# haven-admin network and those named containers are ever touched.
admin_network_verify() {
  local overlay="$1" net=haven-admin pinned members name ip cur bad=0 n
  local -a names=() seen=()
  pinned="$(admin_network_pinned_addrs "$overlay")"
  while read -r name ip; do [[ -n "$name" ]] && names+=("$name"); done <<< "$pinned"
  for n in "${ADMIN_NETWORK_DETACHED[@]:-}"; do
    [[ -n "$n" ]] || continue
    [[ " ${names[*]} " == *" $n "* ]] || names+=("$n")
  done
  for name in "${names[@]}"; do
    [[ "$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null || true)" == true ]] || continue
    ip="$(awk -v n="$name" '$1 == n { print $2 }' <<< "$pinned")"
    members="$(docker network inspect "$net" \
      --format '{{range .Containers}}{{.Name}} {{.IPv4Address}}{{"\n"}}{{end}}')" || {
      warn "Could not list the members of ${net}."; return 1; }
    cur="$(awk -v n="$name" '$1 == n { print $2 }' <<< "$members")"; cur="${cur%%/*}"
    if [[ -z "$cur" ]]; then
      warn "${name} is running but not attached to ${net}; reattaching${ip:+ at ${ip}}."
      event "admin_network_reattach" "container=${name}"
      if [[ -n "$ip" ]]; then docker network connect --ip "$ip" "$net" "$name" >/dev/null 2>&1 || true
      else docker network connect "$net" "$name" >/dev/null 2>&1 || true; fi
      members="$(docker network inspect "$net" \
        --format '{{range .Containers}}{{.Name}} {{.IPv4Address}}{{"\n"}}{{end}}')" || members=""
      cur="$(awk -v n="$name" '$1 == n { print $2 }' <<< "$members")"; cur="${cur%%/*}"
    fi
    if [[ -z "$cur" ]]; then
      warn "${name} is not attached to ${net} and reattaching failed."; bad=1
    elif [[ -n "$ip" && "$cur" != "$ip" ]]; then
      warn "${name} is on ${cur} on ${net}, expected ${ip}."; bad=1
    else
      ok "${name} is attached to ${net}${ip:+ at ${ip}}"
    fi
  done
  if (( bad )); then event "admin_network_verify_failed"; return 1; fi
  event "admin_network_verified"
}
