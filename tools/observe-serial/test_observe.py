#!/usr/bin/env python3
"""Offline check: feed a pty fake board lines, assert the log captured them.

No hardware needed. Run: python3 test_observe.py
"""

import os
import pty
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def wait_for(path, needle, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(path) and needle in open(path, encoding="utf-8").read():
            return True
        time.sleep(0.1)
    return False


def main():
    master, slave = pty.openpty()
    device = os.ttyname(slave)
    with tempfile.TemporaryDirectory() as tmp:
        logfile = os.path.join(tmp, "board2-test.log")
        proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "observe.py"),
             "--label", "board2", "--device", device,
             "--baud", "115200", "--logfile", logfile],
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
        )
        try:
            os.write(master, b"Installing...\r\nFW board2 v9.9.9\r\n")
            assert wait_for(logfile, "FW board2 v9.9.9"), "banner line never reached the log"
            # Partial line (no newline) must flush after ~1 s of quiet.
            os.write(master, b"partial-no-newline")
            assert wait_for(logfile, "partial-no-newline"), "partial line never flushed"
            print("PASS: lines and partial-line flush reached the log")
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            os.close(master)
            os.close(slave)


if __name__ == "__main__":
    main()
