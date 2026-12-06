#!/usr/bin/env bash
# Serial observation environment: one tmux window per board, each owned by
# observe.py (timestamped line logging + auto-reconnect). See README.md.
#
#   observe.sh start            create the `boards` tmux session
#   observe.sh stop             kill the session (releases every serial port)
#   observe.sh status           windows, devices, latest logs
#   observe.sh read <board> [n] capture-pane recent output (agent fast path)
#   observe.sh log  <board> [n] tail the board's log file
#   observe.sh pause <board>    Ctrl-C the monitor (frees the port for flashing)
#   observe.sh resume <board>   restart the monitor in the same pane
#   observe.sh attach           attach this terminal to the session
#
# Note: this host's tmux is 1-based (base-index 1) — windows are addressed by
# name everywhere below, never by a hardcoded index.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$DIR/../.." && pwd)"
SESSION="boards"
CONF="$DIR/boards.conf"
LOGDIR="$DIR/logs"
BAUD="${OBSERVE_BAUD:-115200}"

die() { echo "[observe] $*" >&2; exit 1; }

detect_ports() {
  # `|| continue` keeps the loop (and this function's status) at 0 under
  # pipefail even when a glob matches nothing — otherwise set -e kills callers.
  local p
  for p in /dev/cu.usbserial-* /dev/cu.wchusbserial-* /dev/cu.SLAB_USBtoUART*; do
    [ -e "$p" ] || continue
    printf '%s\n' "$p"
  done | sort -u
}

# boards.conf holds `label=device` lines. First run guesses by sorted port
# order — verify each window against the board's `FW <board> v...` banner
# and fix the file if the guess is wrong.
ensure_conf() {
  [ -f "$CONF" ] && return 0
  local ports; ports="$(detect_ports)"
  [ -n "$ports" ] || die "no USB serial devices found (/dev/cu.usbserial-* etc.) — plug a board in first"
  {
    echo "# Local board -> serial mapping. Guessed by sorted port order on first run;"
    echo "# verify each window's FW banner, then fix labels here if needed."
    local i=1 p
    for p in $ports; do printf 'board%s=%s\n' "$i" "$p"; i=$((i + 1)); done
  } > "$CONF"
  echo "[observe] wrote guessed mapping to $CONF:"
  cat "$CONF"
}

device_for() {
  grep -E "^$1=" "$CONF" 2>/dev/null | head -1 | cut -d= -f2- || true
}

# Panes run an interactive shell (see cmd_start): a non-interactive wrapper
# shell shares the foreground process group and dies from the same SIGINT
# that stops the monitor, taking the whole session with it.
monitor_cmd() { # board device logfile
  printf "python3 '%s/observe.py' --label '%s' --device '%s' --baud '%s' --logfile '%s'" \
    "$DIR" "$1" "$2" "$BAUD" "$3"
}

ensure_session() { tmux has-session -t "$SESSION" 2>/dev/null || die "session '$SESSION' not running — run: $DIR/observe.sh start"; }

window_exists() { tmux list-windows -t "$SESSION" -F '#{window_name}' 2>/dev/null | grep -qx "$1"; }

latest_log() { ls -t "$LOGDIR/$1"-*.log 2>/dev/null | head -1 || true; }

# Who holds the serial device? pane_current_command reports the pane's shell,
# not the monitor, so pause/resume guards key off the actual port owner.
holder_pid() { lsof -t "$1" 2>/dev/null | head -1 || true; }

monitor_running() { # board device
  local pid comm
  pid="$(holder_pid "$2")"
  [ -n "$pid" ] || return 1
  comm="$(ps -o comm= -p "$pid" 2>/dev/null || true)"
  case "$comm" in *python*) return 0 ;; *) return 1 ;; esac
}

cmd_start() {
  ensure_conf
  if tmux has-session -t "$SESSION" 2>/dev/null; then
    echo "[observe] session '$SESSION' already running:"
    cmd_status
    return 0
  fi
  mkdir -p "$LOGDIR"
  local run_id; run_id="$(date +%Y%m%d-%H%M%S)"
  local first=1 board device log cmd
  while IFS='=' read -r board device; do
    case "$board" in ''|\#*) continue ;; esac
    log="$LOGDIR/${board}-${run_id}.log"
    cmd="$(monitor_cmd "$board" "$device" "$log")"
    if [ "$first" -eq 1 ]; then
      tmux new-session -d -s "$SESSION" -n "$board" -c "$REPO_ROOT" "exec ${SHELL:-/bin/zsh}"
      first=0
    else
      tmux new-window -a -t "$SESSION" -n "$board" -c "$REPO_ROOT" "exec ${SHELL:-/bin/zsh}"
    fi
    # The pane shell reads this from its tty input buffer once it is up.
    tmux send-keys -t "$SESSION:$board" "$cmd" Enter
    echo "[observe] $board -> $device (log: $log)"
  done < "$CONF"
  tmux set-option -t "$SESSION" history-limit 200000 >/dev/null 2>&1 || true
  echo "[observe] session '$SESSION' up — attach with: tmux attach -t $SESSION"
}

cmd_stop() {
  ensure_session
  tmux kill-session -t "$SESSION"
  echo "[observe] session '$SESSION' stopped; serial ports released"
}

cmd_status() {
  ensure_conf
  echo "== tmux session: $SESSION =="
  tmux list-windows -t "$SESSION" -F '  window #{window_index} #{window_name}' 2>/dev/null \
    || echo "  (not running)"
  echo "== boards =="
  local board device log
  while IFS='=' read -r board device; do
    case "$board" in ''|\#*) continue ;; esac
    log="$(latest_log "$board")"
    if [ -e "$device" ]; then echo "  $board  $device  plugged in"; else echo "  $board  $device  NOT plugged in"; fi
    if monitor_running "$board" "$device"; then echo "         monitor: running (pid $(holder_pid "$device"))"; else echo "         monitor: not holding the port"; fi
    [ -n "$log" ] && echo "         latest log: $log ($(wc -l < "$log" | tr -d ' ') lines)" || true
  done < "$CONF"
}

cmd_read() {
  local board="${1:?usage: observe.sh read <board> [lines]}" lines="${2:-80}"
  ensure_conf; ensure_session
  window_exists "$board" || die "no window '$board' — have: $(tmux list-windows -t "$SESSION" -F '#{window_name}' | tr '\n' ' ')"
  tmux capture-pane -t "$SESSION:$board" -p -S "-$lines"
}

cmd_log() {
  local board="${1:?usage: observe.sh log <board> [lines]}" lines="${2:-100}"
  local log; log="$(latest_log "$board")"
  [ -n "$log" ] || die "no log file for '$board' yet (start the session first)"
  tail -n "$lines" "$log"
}

cmd_pause() {
  local board="${1:?usage: observe.sh pause <board>}"
  ensure_conf; ensure_session
  window_exists "$board" || die "no window '$board'"
  tmux send-keys -t "$SESSION:$board" C-c
  local device; device="$(device_for "$board")"
  sleep 1
  if [ -n "$device" ] && [ -e "$device" ] && lsof -t "$device" >/dev/null 2>&1; then
    echo "[observe] $board: port $device STILL held by: $(lsof -t "$device" | tr '\n' ' ')"
  else
    echo "[observe] $board paused — $device is free for flashing"
  fi
}

cmd_resume() {
  local board="${1:?usage: observe.sh resume <board>}"
  ensure_conf; ensure_session
  window_exists "$board" || die "no window '$board'"
  local device; device="$(device_for "$board")"; [ -n "$device" ] || die "no device mapped for '$board' in $CONF"
  if monitor_running "$board" "$device"; then die "$board monitor still running (holds $device) — pause it first"; fi
  mkdir -p "$LOGDIR"
  local log cmd run_id; run_id="$(date +%Y%m%d-%H%M%S)"
  log="$LOGDIR/${board}-${run_id}.log"
  cmd="$(monitor_cmd "$board" "$device" "$log")"
  tmux send-keys -t "$SESSION:$board" "$cmd" Enter
  echo "[observe] $board resumed -> $device (log: $log)"
}

cmd_restart() {
  local board="${1:?usage: observe.sh restart <board>}"
  ensure_conf; ensure_session
  local device; device="$(device_for "$board")"
  if [ -n "$device" ] && monitor_running "$board" "$device"; then cmd_pause "$board"; fi
  sleep 1
  cmd_resume "$board"
}

cmd_add() {
  local board="${1:?usage: observe.sh add <board> <device>}" device="${2:?usage: observe.sh add <board> <device>}"
  ensure_conf; ensure_session
  window_exists "$board" && die "window '$board' already exists"
  [ -e "$device" ] || die "device $device not present — plug the board in first"
  if monitor_running "$board" "$device"; then die "$device is already held by pid $(holder_pid "$device")"; fi
  grep -qE "^$board=" "$CONF" || printf '%s=%s\n' "$board" "$device" >> "$CONF"
  mkdir -p "$LOGDIR"
  local run_id log cmd; run_id="$(date +%Y%m%d-%H%M%S)"
  log="$LOGDIR/${board}-${run_id}.log"
  cmd="$(monitor_cmd "$board" "$device" "$log")"
  tmux new-window -a -t "$SESSION" -n "$board" -c "$REPO_ROOT" "exec ${SHELL:-/bin/zsh}"
  tmux send-keys -t "$SESSION:$board" "$cmd" Enter
  echo "[observe] $board -> $device (log: $log)"
}

cmd_attach() { ensure_session; tmux attach-session -t "$SESSION"; }

case "${1:-}" in
  start)   cmd_start ;;
  stop)    cmd_stop ;;
  status)  cmd_status ;;
  read)    shift; cmd_read "$@" ;;
  log)     shift; cmd_log "$@" ;;
  pause)   shift; cmd_pause "$@" ;;
  resume)  shift; cmd_resume "$@" ;;
  restart) shift; cmd_restart "$@" ;;
  attach)  cmd_attach ;;
  add)     shift; cmd_add "$@" ;;
  *) echo "usage: observe.sh {start|stop|status|add <board> <device>|read <board> [n]|log <board> [n]|pause <board>|resume <board>|restart <board>|attach}" >&2; exit 2 ;;
esac
