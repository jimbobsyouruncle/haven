#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/lib/progress.sh
# PURPOSE (plain English):
#   Show progress while a slow deploy phase runs. Sourcing this file defines
#   functions only.
#
#   haven_progress_start <phase> / haven_progress_stop
#       Background heartbeat: one log line per HAVEN_PROGRESS_INTERVAL seconds
#       (default 60, 0 or less disables it) with elapsed seconds and the phase.
#       The loop is always killed by haven_progress_stop.
# ---------------------------------------------------------------------------

# --- progress heartbeat ----------------------------------------------------
# One line per interval while a long phase runs, so a silent wait is visible in
# the install log. Interval 0 (or bad input) disables the heartbeat.
haven_progress_start() {
  local phase="$1"
  if [[ -v HAVEN_PROGRESS_INTERVAL && -v HYBRID_PROGRESS_INTERVAL &&
        "$HAVEN_PROGRESS_INTERVAL" != "$HYBRID_PROGRESS_INTERVAL" ]]; then
    printf 'progress: conflicting progress interval aliases\n' >&2
    return 2
  fi
  HAVEN_PROGRESS_INTERVAL="${HAVEN_PROGRESS_INTERVAL-${HYBRID_PROGRESS_INTERVAL-}}"
  local interval="${HAVEN_PROGRESS_INTERVAL:-60}"

  [[ "$interval" =~ ^[0-9]+$ ]] || interval=60
  (( interval > 0 )) || return 0

  HAVEN_PROGRESS_START=$SECONDS

  (
    while :; do
      # `wait` on a background sleep is interruptible, so the kill below takes
      # effect at once instead of at the end of the interval.
      sleep "$interval" &
      wait $! || exit 0
      elapsed=$(( SECONDS - HAVEN_PROGRESS_START ))
      if declare -F log >/dev/null 2>&1; then
        log "progress: phase=${phase} elapsed=${elapsed}s"
      else
        printf 'progress: phase=%s elapsed=%ss\n' "$phase" "$elapsed"
      fi
    done
  ) &
  HAVEN_PROGRESS_PID=$!
}

haven_progress_stop() {
  if [[ -n "${HAVEN_PROGRESS_PID:-}" ]]; then
    kill "$HAVEN_PROGRESS_PID" 2>/dev/null || true
    wait "$HAVEN_PROGRESS_PID" 2>/dev/null || true
    HAVEN_PROGRESS_PID=""
  fi
  return 0
}
