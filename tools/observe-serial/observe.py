#!/usr/bin/env python3
"""Own one board's UART and timestamp every serial line to stdout + a log file.

Stdlib only (this Mac has no pyserial). Runs forever: if the board is
unplugged or the USB device vanishes, it retries every 2 s and resumes
when the port reappears, so the tmux pane never needs restarting.
"""

import argparse
import datetime
import os
import select
import signal
import sys
import termios
import time

# macOS termios lacks the B460800/B921600 constants — register only what exists.
BAUDS = {
    baud: getattr(termios, f"B{baud}")
    for baud in (9600, 38400, 57600, 115200, 230400, 460800, 921600)
    if hasattr(termios, f"B{baud}")
}

RETRY_S = 2  # reconnect cadence while the device is missing


def configure_raw(fd: int, baud: int) -> None:
    """Switch the fd to raw 8N1 at `baud` (ESP32 Serial defaults)."""
    attrs = termios.tcgetattr(fd)
    attrs[0] &= ~(termios.BRKINT | termios.ICRNL | termios.INPCK | termios.ISTRIP | termios.IXON)
    attrs[1] &= ~termios.OPOST
    attrs[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN)
    attrs[2] &= ~(termios.CSIZE | termios.PARENB)
    attrs[2] |= termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[4] = attrs[5] = BAUDS[baud]
    attrs[6][termios.VMIN] = 1
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)


class Observer:
    def __init__(self, label: str, device: str, baud: int, logfile: str):
        self.label = label
        self.device = device
        self.baud = baud
        os.makedirs(os.path.dirname(os.path.abspath(logfile)), exist_ok=True)
        # Line-buffered append: the log stays readable while we run.
        self.log = open(logfile, "a", encoding="utf-8", buffering=1)
        self.attached = False

    def emit(self, text: str) -> None:
        stamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        line = f"[{stamp}] {text}"
        print(line, flush=True)
        self.log.write(line + "\n")

    def open_device(self) -> int:
        fd = os.open(self.device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            configure_raw(fd, self.baud)
        except Exception:
            os.close(fd)
            raise
        return fd

    def pump(self, fd: int) -> None:
        """Stream lines until the device errors out (unplug/reset shows as OSError)."""
        buf = b""
        last_data = time.monotonic()
        while True:
            ready, _, _ = select.select([fd], [], [], 0.5)
            if not ready:
                # Flush a partial line (e.g. "Connecting WiFi" dots) after 1 s quiet.
                if buf and time.monotonic() - last_data > 1.0:
                    self.emit(buf.decode("utf-8", "replace").rstrip("\r"))
                    buf = b""
                continue
            data = os.read(fd, 4096)
            if not data:
                raise OSError("end of stream (device gone)")
            last_data = time.monotonic()
            buf += data
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                self.emit(raw.decode("utf-8", "replace").rstrip("\r"))

    def run(self) -> None:
        self.emit(f"[observe] {self.label}: watching {self.device} @ {self.baud}, Ctrl-C stops")
        while True:
            fd = None
            try:
                fd = self.open_device()
                self.emit(f"[observe] {self.label}: attached {self.device}")
                self.attached = True
                self.pump(fd)
            except (KeyboardInterrupt, SystemExit):
                raise
            except OSError as exc:
                # Announce a detach once; stay quiet while it is simply absent.
                if self.attached:
                    self.emit(f"[observe] {self.label}: {self.device} gone ({exc}); waiting…")
                    self.attached = False
            finally:
                if fd is not None:
                    os.close(fd)
            time.sleep(RETRY_S)

    def close(self) -> None:
        self.log.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Timestamped serial observer for one board.")
    parser.add_argument("--label", required=True, help="board label, e.g. board1")
    parser.add_argument("--device", required=True, help="serial device, e.g. /dev/cu.usbserial-0001")
    parser.add_argument("--baud", type=int, default=115200, choices=sorted(BAUDS))
    parser.add_argument("--logfile", required=True, help="append timestamped lines here too")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    obs = Observer(args.label, args.device, args.baud, args.logfile)
    try:
        obs.run()
    except (KeyboardInterrupt, SystemExit):
        obs.emit(f"[observe] {args.label}: stopped")
    finally:
        obs.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
