#!/usr/bin/env python3
"""Smoke test against an already-running gateway (local, bench, or tunnel).

  GW_TOKEN=… python3 tools/smoke.py --url ws://127.0.0.1:8091
  GW_TOKEN=… python3 tools/smoke.py --url wss://env-gw.siravidthongsook.net

Plays fake board2 + fake viewer and checks the four things that matter on a
deployment: health, telemetry board→viewer, token-gated cmd viewer→board with
the token stripped, and a wrong token being dropped.
"""

import argparse
import asyncio
import json
import os
import sys

import aiohttp

FAILS = 0


def ok(label, cond, detail=""):
    global FAILS
    if cond:
        print(f"PASS  {label}" + (f"  [{detail}]" if detail else ""))
    else:
        FAILS += 1
        print(f"FAIL  {label}  [{detail}]")


async def wait_frame(ws, pred, timeout=3.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        left = end - loop.time()
        if left <= 0:
            return None
        try:
            msg = await ws.receive_json(timeout=left)
        except asyncio.TimeoutError:
            return None
        if pred(msg):
            return msg


async def silent(ws, seconds=1.0):
    try:
        msg = await ws.receive_json(timeout=seconds)
        return msg
    except asyncio.TimeoutError:
        return None


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="ws://127.0.0.1:8091")
    args = ap.parse_args()

    token = os.environ.get("GW_TOKEN", "").strip()
    if not token:
        raise SystemExit("set GW_TOKEN to the gateway's command token")
    base = args.url.rstrip("/")
    http_base = base.replace("wss://", "https://").replace("ws://", "http://")

    async with aiohttp.ClientSession() as s:
        async with s.get(f"{http_base}/health") as r:
            health = await r.json()
            ok("/health", r.status == 200 and health.get("status") == "ok", json.dumps(health))
        async with s.get(f"{http_base}/") as r:
            ok("/ viewer page", r.status == 200 and "ESP32 Remote Ops" in await r.text())

        viewer = await s.ws_connect(f"{base}/ws/viewer")
        status = await wait_frame(viewer, lambda m: m.get("type") == "status")
        ok("viewer gets status", status is not None, json.dumps(status))

        board = await s.ws_connect(f"{base}/ws/board2")
        await board.send_str(json.dumps({"type": "hello", "board": "board2", "fw": "2.0.0"}))
        await wait_frame(viewer, lambda m: m.get("type") == "status" and m.get("board2") is True)

        telemetry = {"type": "telemetry", "mq135": 2450, "mqScore": 80, "mqLevel": "Good",
                     "soundDb": 40.1, "fanMode": "auto", "fanPercent": 0,
                     "board1Online": False, "temperature": None, "humidity": None,
                     "pir": None, "lux": None, "fw": "2.0.0"}
        await board.send_str(json.dumps(telemetry))
        got = await wait_frame(viewer, lambda m: m.get("type") == "telemetry")
        ok("telemetry board2 -> viewer", got is not None and got.get("mq135") == 2450)

        await viewer.send_str(json.dumps({"type": "cmd", "op": "fan", "speed": 55, "token": token}))
        cmd = await wait_frame(board, lambda m: m.get("type") == "cmd")
        ok("token cmd forwarded", cmd is not None and cmd.get("speed") == 55, json.dumps(cmd))
        ok("token stripped", cmd is not None and "token" not in cmd)

        await board.send_str(json.dumps({"type": "ack", "op": "fan", "ok": True}))
        ack = await wait_frame(viewer, lambda m: m.get("type") == "ack")
        ok("ack reaches viewer", ack is not None and ack.get("ok") is True)

        await viewer.send_str(json.dumps({"type": "cmd", "op": "fan", "mode": "auto", "token": "wrong"}))
        leaked = await silent(board, 1.0)
        ok("wrong token dropped", leaked is None, json.dumps(leaked))

        await viewer.send_str(json.dumps({"type": "cmd", "op": "fan", "mode": "warp", "token": token}))
        err = await wait_frame(viewer, lambda m: m.get("type") == "ack")
        ok("bad fan cmd error string", err is not None and err.get("error") == "bad fan cmd",
           json.dumps(err))

        await board.close()
        await viewer.close()

    print(f"\n{'FAILED' if FAILS else 'OK'} — {FAILS} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
