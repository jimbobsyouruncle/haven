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

# admin_network_reconcile OVERLAY: return 0 when the network is absent, already
# correct, or removed; return 1 (after a warn) when it could not be removed.
admin_network_reconcile() {
  local overlay="$1" net=haven-admin want found have id
  local -a attached=()
  want="$(admin_network_pinned_subnet "$overlay")"
  [[ "$want" =~ ^[0-9.]+/[0-9]+$ ]] || { warn "Cannot read the pinned haven-admin subnet from ${overlay}."; return 1; }

  found="$(docker network ls --filter "name=^${net}\$" --format '{{.Name}}')" || {
    warn "Could not list Docker networks."; return 1; }
  if [[ "$found" != *"$net"* ]]; then
    log "haven-admin network: absent; compose creates it with ${want}."
    event "admin_network_absent"
    return 0
  fi

  # One line: the IPv6 flag, then every IPAM subnet. Correct = IPv4-only and
  # exactly the pinned subnet.
  have="$(docker network inspect "$net" \
    --format '{{.EnableIPv6}} {{range .IPAM.Config}}{{.Subnet}} {{end}}')" || {
    warn "Could not inspect the ${net} network."; return 1; }
  have="${have%"${have##*[![:space:]]}"}"
  if [[ "$have" == "false ${want}" ]]; then
    ok "haven-admin network already uses ${want}"
    event "admin_network_ok"
    return 0
  fi

  warn "haven-admin network has '${have}', not ${want}: recreating it before compose up (#484)."
  event "admin_network_mismatch" "have=${have// /_}" "want=${want}"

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
