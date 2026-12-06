# Embedded project (ESP32 Board 1 + Board 2)

## Serial observation — always use it

**Rule: never work on the boards blind.** Every firmware change, flash, reset,
or debugging session goes through the observation environment in
`tools/observe-serial/` (tmux session `boards`, one window per board,
timestamped logs under `tools/observe-serial/logs/`).

1. **Start before board work.** If `boards` is not running, run
   `tools/observe-serial/observe.sh start` first. Confirm with
   `observe.sh status` that each plugged board's device is present.
2. **Read via tmux, not ad-hoc monitors.** Read board output with
   `tools/observe-serial/observe.sh read <board1|board2> [lines]`
   (tmux `capture-pane`) or `observe.sh log <board>` for full history.
   Never open `/dev/cu.usbserial-*` with `screen`/`cat`/another monitor —
   the observe monitor is the single owner of each port.
3. **Read before and after every action.** After any flash, reset, code
   change, or configuration tweak, re-read the affected board's pane and
   reason from those lines (boot banner, errors, telemetry) — quote them
   when reporting what happened.
4. **Pause only to flash.** Uploads need the port free:
   `observe.sh pause <board>` → flash → `observe.sh resume <board>`, then
   read the boot banner to confirm the new firmware came up.
5. **Trust the banner over the label.** Window names come from
   `tools/observe-serial/boards.conf`; if a window's `FW <board> v...`
   banner disagrees with its label, fix `boards.conf` and `restart` that
   board instead of reporting under the wrong name.
6. **If a board is unplugged, say so.** `status` showing a device missing
   is a finding to report, not a reason to silently skip serial checks.

Background and mechanics: `tools/observe-serial/README.md`.
Plan/task docs: `personal_docs/` (git-ignored). Gateway + OTA server
sources: `server/`.
