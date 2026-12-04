#!/usr/bin/env python3
"""Local protocol test for esp32-gw — no hardware, no tunnel.

Starts app/main.py on 127.0.0.1:18091, then drives two fake boards and a fake
viewer over real WebSockets and checks every rule task 02 owns:

  * viewer page served, /health ok
  * board2 hello + telemetry reach the viewer
  * correct token -> cmd forwarded (token stripped) -> board ack -> viewer
  * missing / wrong token -> cmd dropped, log line, no forward
  * malformed fan cmd -> ack ok:false error "bad fan cmd", no forward
  * {"op":"ota"} -> forwarded like a fan cmd, token stripped; dropped without it
  * board "arduino" subprotocol accepted without a per-connect warning
  * board1 telemetry with missing fields -> ack "bad b1 fields", no relay
  * board1 telemetry with all fields -> relayed to board2 behind a src tag
  * board2 disconnect -> viewers get board2:false

Usage: .venv/bin/python tools/selftest.py
"""

import asyncio
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time

import aiohttp

ROOT = pathlib.Path(__file__).resolve().parent.parent
APP = ROOT / "app" / "main.py"
TOKEN = "selftest-token-8f3c1d"
PORT = 18091
BASE = f"http://127.0.0.1:{PORT}"
WS = f"ws://127.0.0.1:{PORT}"

failures: list[str] = []
checks = 0


def ok(label: str, detail: str = "") -> None:
    global checks
    checks += 1
    print(f"PASS  {label}" + (f"  [{detail}]" if detail else ""))


def bad(label: str, detail: str) -> None:
    global checks
    checks += 1
    failures.append(label)
    print(f"FAIL  {label}  [{detail}]")


async def recv_json(ws: aiohttp.ClientWebSocketResponse, timeout: float) -> dict:
    msg = await ws.receive_json(timeout=timeout)
    if not isinstance(msg, dict):
        raise AssertionError(f"non-object frame: {msg!r}")
    return msg


async def expect(ws, pred, label: str, timeout: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError("timeout waiting for frame")
        msg = await recv_json(ws, left)
        if pred(msg):
            return msg


async def expect_silence(ws, label: str, seconds: float = 0.7) -> None:
    try:
        msg = await recv_json(ws, seconds)
    except asyncio.TimeoutError:
        ok(label, "no frame")
        return
    bad(label, f"unexpected frame {msg}")


def free_port(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


async def wait_health(session: aiohttp.ClientSession, log_path: pathlib.Path) -> dict:
    for _ in range(80):
        try:
            async with session.get(f"{BASE}/health") as r:
                if r.status == 200:
                    return await r.json()
        except aiohttp.ClientError:
            pass
        await asyncio.sleep(0.1)
    raise SystemExit(f"gateway never became healthy; log:\n{log_path.read_text()}")


async def run(proc: subprocess.Popen, log_path: pathlib.Path) -> None:
    async with aiohttp.ClientSession() as session:
        health = await wait_health(session, log_path)
        if health.get("status") == "ok" and health.get("board2") is False:
            ok("GET /health", json.dumps(health))
        else:
            bad("GET /health", json.dumps(health))

        async with session.get(f"{BASE}/") as r:
            body = await r.text()
            if r.status == 200 and "ESP32 Remote Ops" in body and 'caps === "turbo"' in body:
                ok("GET / serves the viewer page", f"{len(body)} bytes")
            else:
                bad("GET / serves the viewer page", f"status={r.status}")

        viewer = await session.ws_connect(f"{WS}/ws/viewer")
        status = await expect(viewer, lambda m: m.get("type") == "status", "viewer status on connect")
        if status.get("board2") is False and status.get("board1") is False:
            ok("viewer starts with both boards offline")
        else:
            bad("viewer starts with both boards offline", json.dumps(status))

        board2 = await session.ws_connect(f"{WS}/ws/board2", protocols=["arduino"])
        await board2.send_str(json.dumps({"type": "hello", "board": "board2", "fw": "2.0.0"}))
        status = await expect(viewer, lambda m: m.get("type") == "status" and m.get("fw") == "2.0.0",
                              "viewer sees board2 online with its fw")
        if status.get("fw") == "2.0.0":
            ok("hello fw reaches the viewer status")
        else:
            bad("hello fw reaches the viewer status", json.dumps(status))

        telemetry = {
            "type": "telemetry", "mq135": 2450, "mqScore": 82, "mqLevel": "Good",
            "soundDb": 41.2, "fanMode": "auto", "fanPercent": 0,
            "board1Online": True, "temperature": 31.5, "humidity": 62.0,
            "pir": 1, "lux": 180.0, "fw": "2.0.0",
        }
        await board2.send_str(json.dumps(telemetry))
        got = await expect(viewer, lambda m: m.get("type") == "telemetry", "telemetry board2 -> viewer")
        if got.get("temperature") == 31.5 and got.get("fw") == "2.0.0":
            ok("telemetry fields pass through unchanged")
        else:
            bad("telemetry fields pass through unchanged", json.dumps(got))

        # --- correct token: forwarded, token stripped, ack comes back ---------
        await viewer.send_str(json.dumps({"type": "cmd", "op": "fan", "speed": 70, "token": TOKEN}))
        cmd = await expect(board2, lambda m: m.get("type") == "cmd", "cmd forwarded to board2")
        if cmd.get("speed") == 70 and "token" not in cmd:
            ok("token is stripped before the board sees the cmd")
        else:
            bad("token is stripped before the board sees the cmd", json.dumps(cmd))

        await board2.send_str(json.dumps({"type": "ack", "op": "fan", "ok": True}))
        ack = await expect(viewer, lambda m: m.get("type") == "ack", "board ack reaches the viewer")
        if ack.get("ok") is True:
            ok("ack ok:true relayed")
        else:
            bad("ack ok:true relayed", json.dumps(ack))

        # --- no token / wrong token: dropped, nothing forwarded --------------
        await viewer.send_str(json.dumps({"type": "cmd", "op": "fan", "mode": "auto"}))
        await expect_silence(board2, "cmd without token is dropped")
        await viewer.send_str(json.dumps({"type": "cmd", "op": "fan", "mode": "auto", "token": "nope"}))
        await expect_silence(board2, "cmd with wrong token is dropped")

        # --- malformed fan cmd: gateway ack error, no forward ----------------
        await viewer.send_str(json.dumps({"type": "cmd", "op": "fan", "mode": "warp", "token": TOKEN}))
        err = await expect(viewer, lambda m: m.get("type") == "ack", "malformed cmd ack")
        if err.get("ok") is False and err.get("error") == "bad fan cmd":
            ok("error string is exactly 'bad fan cmd'", json.dumps(err))
        else:
            bad("error string is exactly 'bad fan cmd'", json.dumps(err))
        await expect_silence(board2, "malformed cmd is not forwarded")

        await viewer.send_str(json.dumps({"type": "cmd", "op": "fan", "speed": 250, "token": TOKEN}))
        err = await expect(viewer, lambda m: m.get("type") == "ack", "out-of-range speed ack")
        if err.get("error") == "bad fan cmd":
            ok("out-of-range speed is a bad fan cmd")
        else:
            bad("out-of-range speed is a bad fan cmd", json.dumps(err))

        # --- ota check: same token gate, no payload to shape-check ------------
        await viewer.send_str(json.dumps({"type": "cmd", "op": "ota", "token": TOKEN}))
        ota = await expect(board2, lambda m: m.get("op") == "ota", "ota cmd forwarded to board2")
        if ota.get("type") == "cmd" and ota.get("op") == "ota" and "token" not in ota:
            ok("ota cmd forwarded with op intact and token stripped", json.dumps(ota))
        else:
            bad("ota cmd forwarded with op intact and token stripped", json.dumps(ota))

        await board2.send_str(json.dumps({"type": "ack", "op": "ota", "ok": True}))
        ota_ack = await expect(viewer, lambda m: m.get("op") == "ota", "ota ack reaches the viewer")
        if ota_ack.get("ok") is True:
            ok("ota ack ok:true relayed")
        else:
            bad("ota ack ok:true relayed", json.dumps(ota_ack))

        await viewer.send_str(json.dumps({"type": "cmd", "op": "ota"}))
        await expect_silence(board2, "ota cmd without token is dropped", seconds=0.9)

        # --- board1 relay ----------------------------------------------------
        board1 = await session.ws_connect(f"{WS}/ws/board1")
        await board1.send_str(json.dumps({"type": "hello", "board": "board1", "fw": "1.0.0"}))
        status = await expect(viewer, lambda m: m.get("type") == "status" and m.get("board1") is True
                              and m.get("fw1") == "1.0.0", "viewer sees board1 online")
        if status.get("fw1") == "1.0.0":
            ok("board1 hello fw reaches the viewer status as fw1")
        else:
            bad("board1 hello fw reaches the viewer status as fw1", json.dumps(status))

        await board1.send_str(json.dumps({"type": "telemetry", "temperature": 30.0}))
        err = await expect(board1, lambda m: m.get("type") == "ack", "board1 bad payload ack")
        if err.get("error") == "bad b1 fields" and "humidity" in err.get("missing", []):
            ok("error string is exactly 'bad b1 fields'", json.dumps(err))
        else:
            bad("error string is exactly 'bad b1 fields'", json.dumps(err))
        await expect_silence(board2, "incomplete board1 telemetry is not relayed")

        b1 = {"type": "telemetry", "temperature": 30.25, "humidity": 55.5, "pir": 1, "lux": 120.0}
        await board1.send_str(json.dumps(b1))
        relay = await expect(board2, lambda m: m.get("type") == "board1", "board1 telemetry relayed")
        if relay.get("src") == "board1" and relay.get("temperature") == 30.25 and relay.get("lux") == 120.0:
            ok("relay keeps payload and tags src=board1", json.dumps(relay))
        else:
            bad("relay keeps payload and tags src=board1", json.dumps(relay))

        # --- board2 goes away: viewers are told ---------------------------------
        await board2.close()
        status = await expect(viewer, lambda m: m.get("type") == "status" and m.get("board2") is False,
                              "viewer sees board2 offline on disconnect")
        ok("board2:false status on disconnect")

        await board1.close()
        await viewer.close()

    await asyncio.sleep(0.3)
    log_text = log_path.read_text()
    for needle, label in (
        ("cmd ignored from", "cmd ignored line logged"),
        ("missing token", "missing-token cause logged"),
        ("wrong token", "wrong-token cause logged"),
        ("board2: false", "n/a"),
    ):
        if needle == "board2: false":
            continue
        if needle in log_text:
            ok(label)
        else:
            bad(label, "log line not found")
    if "cmd forwarded" in log_text:
        ok("forwarded cmd logged")
    else:
        bad("forwarded cmd logged", "log line not found")

    # aiohttp warns per connect when the client's only subprotocol is unknown;
    # accepting "arduino" must silence it (it reads as an error on stage).
    if "overlap server-known" in log_text:
        bad("no subprotocol warning on board connect", "warning present")
    else:
        ok("no subprotocol warning on board connect")

    if "Traceback" in log_text:
        bad("no traceback in server log", "see log")
    else:
        ok("no traceback in server log")


def main() -> int:
    if not free_port(PORT):
        raise SystemExit(f"port {PORT} is already in use")
    if not (ROOT / ".venv" / "bin" / "python").exists():
        print("note: run with the venv python (.venv/bin/python) or aiohttp must be importable")

    env = dict(os.environ, GW_TOKEN=TOKEN, GW_PORT=str(PORT), GW_BIND="127.0.0.1")
    fd, log_name = tempfile.mkstemp(prefix="esp32-gw-selftest-", suffix=".log")
    os.close(fd)
    log_path = pathlib.Path(log_name)

    with log_path.open("w") as log_file:
        proc = subprocess.Popen(
            [sys.executable, str(APP)],
            cwd=str(ROOT),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            asyncio.run(run(proc, log_path))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    print(f"\n{checks - len(failures)}/{checks} checks passed")
    print(f"server log: {log_path}")
    if failures:
        print("failed: " + ", ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
