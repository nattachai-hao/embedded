# Serial observation environment

Watch every board's UART output while working — one tmux window per board,
each window owned by a small stdlib-only monitor (`observe.py`) that
timestamps every line (`[HH:MM:SS.mmm] ...`) to the pane **and** an
append-only log file, and auto-reconnects if USB drops.

```text
Board 1 ──USB serial──► observe.py ──► tmux window "board1" ──► tools/observe-serial/logs/board1-<run>.log
Board 2 ──USB serial──► observe.py ──► tmux window "board2" ──► tools/observe-serial/logs/board2-<run>.log
                                        session: boards   (this host's tmux is 1-based; windows use names)
```

## Commands

```bash
cd tools/observe-serial
./observe.sh start               # create tmux session `boards`, one window per board in boards.conf
./observe.sh status              # windows, plugged-in? latest log per board
./observe.sh read board2 120     # last ~120 lines from the board2 pane (agent fast path)
./observe.sh log board1 100      # tail the board1 log file (full history)
./observe.sh pause board2        # Ctrl-C the monitor — frees the serial port for flashing
./observe.sh resume board2       # restart the monitor in the same pane
./observe.sh restart board2      # pause + resume
./observe.sh stop                # kill the session, release all ports
./observe.sh add board2 /dev/cu.usbserial-3   # new board on a running session
tmux attach -t boards            # watch live yourself (the agent reads the same panes)
```

## Board labels (`boards.conf`, local + gitignored)

First `start` guesses the mapping by sorted `/dev/cu.usbserial-*` order and
writes `boards.conf`. Verify each window against the board's boot banner
(`FW board1 v...` / `FW board2 v...` printed at `Serial.begin`), and fix the
`label=device` lines if the guess is wrong, then `restart`.

## Rules that hold

1. **One reader per port.** The monitor owns the UART. While it runs, flash
   uploads (Arduino IDE / esptool) will fail with "port busy" — `pause` the
   board first, flash, then `resume`.
2. **Attaching may reset the board once.** Opening the port toggles the
   ESP32 auto-reset lines (DTR/RTS); expect one boot banner right after
   `start`/`resume`. That is also convenient: the boot log is captured.
3. **Both boards are 115200 8N1** (`Serial.begin(115200)` in each .ino);
   override with `OBSERVE_BAUD=...` if a sketch changes it.
4. **Logs are disposable evidence**, kept in `logs/` (gitignored): one
   `boardN-YYYYMMDD-HHMMSS.log` per monitor run, across reconnects.
5. Reconnect is automatic: unplug/replug or a board reset keeps the same
   pane and log; the monitor prints `attached`/`gone` transition lines.

## Offline check

```bash
python3 test_observe.py   # pty fake board: lines + partial flush land in the log
```
