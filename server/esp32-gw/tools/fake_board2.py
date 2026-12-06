#!/usr/bin/env python3
"""Fake Board 2 for bench work: hello + 1 s telemetry, applies fan cmds, acks.

Mirrors the firmware contract from 02-remote-gateway.md, including the exact
validator behaviour a 2.0.0 build has (auto/manual only -> everything else is
"bad fan cmd"). Add --caps turbo --fw 2.1.0 to see the viewer's TURBO button.

Usage:
  python3 tools/fake_board2.py --url ws://127.0.0.1:8091/ws/board2
  python3 tools/fake_board2.py --url wss://env-gw.siravidthongsook.net/ws/board2
"""

import argparse
import asyncio
import json
import math
import time

import aiohttp

MODES = {"auto", "manual"}


def telemetry(state: dict) -> str:
    t = time.time()
    fan_mode = state["mode"]
    fan_pct = state["percent"]
    return json.dumps({
        "type": "telemetry",
        "mq135": int(2450 + 120 * math.sin(t / 9)),
        "mqScore": int(78 + 6 * math.sin(t / 7)),
        "mqLevel": "Good",
        "soundMv": round(400 + 60 * (1 + math.sin(t / 2))),  # p2p wiggle mV
        "soundLoud": (400 + 60 * (1 + math.sin(t / 2))) >= 800,
        "soundDetected": math.sin(t / 2) > 0,
        "fanMode": fan_mode,
        "fanPercent": fan_pct,
        "board1Online": True,
        "temperature": round(29 + 2 * math.sin(t / 20), 2),
        "humidity": round(60 + 3 * math.sin(t / 17), 1),
        "pir": int(t // 10) % 2,
        "lux": 1.0 if math.sin(t / 7) > 0 else 0.0,  # digital DO: light ON/OFF
        "fw": state["fw"],
        **({"caps": "turbo"} if state["caps"] else {}),
    })


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="ws://127.0.0.1:8091/ws/board2")
    ap.add_argument("--fw", default="2.0.0")
    ap.add_argument("--caps", default="")
    args = ap.parse_args()

    state = {"mode": "auto", "percent": 0, "fw": args.fw, "caps": args.caps}

    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with session.ws_connect(args.url, heartbeat=20, max_msg_size=0) as ws:
                    print(f"connected to {args.url}")
                    await ws.send_str(json.dumps({"type": "hello", "board": "board2", "fw": state["fw"]}))
                    while True:
                        try:
                            msg = await ws.receive(timeout=1.0)
                        except asyncio.TimeoutError:
                            await ws.send_str(telemetry(state))
                            continue

                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        try:
                            m = json.loads(msg.data)
                        except ValueError:
                            continue
                        if m.get("type") != "cmd" or m.get("op") != "fan":
                            continue

                        ack = {"type": "ack", "op": "fan"}
                        mode = m.get("mode")
                        speed = m.get("speed")
                        if (mode is not None and mode not in MODES) or \
                           (speed is not None and (not isinstance(speed, int) or not 0 <= speed <= 100)) or \
                           (mode is None and speed is None):
                            ack.update(ok=False, error="bad fan cmd")
                            print("cmd rejected:", m)
                        else:
                            if speed is not None:
                                state["percent"] = speed
                                state["mode"] = mode or "manual"
                            else:
                                state["mode"] = mode
                            ack.update(ok=True)
                            print("cmd applied:", state)
                        await ws.send_str(json.dumps(ack))
            except (aiohttp.ClientError, ConnectionError) as exc:
                print(f"connection failed: {exc}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
