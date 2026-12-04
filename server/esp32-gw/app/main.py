"""esp32-gw — outbound WebSocket relay for the ESP32 env monitor.

One public surface, reachable only through the Cloudflare tunnel:
  GET  /            viewer page
  GET  /health      liveness for compose/audit
  WS   /ws/viewer   browsers: telemetry down, fan cmds up (token required)
  WS   /ws/board2   the hub: telemetry up, cmds down
  WS   /ws/board1   the sender: telemetry relayed to /ws/board2

Viewing is open. Actuation needs GW_TOKEN, which lives in the .env next to
compose.yaml and is never forwarded to a board.
"""

import asyncio
import hmac
import json
import logging
import os
import pathlib
from typing import Optional

from aiohttp import WSMsgType, web

HERE = pathlib.Path(__file__).resolve().parent
VIEWER_FILE = HERE / "viewer.html"

BOARD_IDS = ("board1", "board2")
B1_FIELDS = ("temperature", "humidity", "pir", "lux")
# "turbo" is not a mode every firmware has; the gateway only checks shape and
# lets the board decide, so an old build answers ack ok:false "bad fan cmd".
FAN_MODES = {"auto", "manual", "ai", "turbo"}

boards: dict[str, Optional[web.WebSocketResponse]] = {b: None for b in BOARD_IDS}
board_fw: dict[str, str] = {}
viewers: set[web.WebSocketResponse] = set()
last_telemetry: Optional[str] = None
last_telemetry_at = 0.0
GATEWAY_TOKEN = ""

log = logging.getLogger("esp32-gw")


def fan_cmd_problem(msg: dict) -> str:
    """Shape check only; returns a reason string when the cmd is unusable."""
    if msg.get("op") != "fan":
        return "op is not fan"
    mode = msg.get("mode")
    speed = msg.get("speed")
    if mode is None and speed is None:
        return "neither mode nor speed"
    if mode is not None and (not isinstance(mode, str) or mode not in FAN_MODES):
        return f"unknown mode {mode!r}"
    if speed is not None:
        if isinstance(speed, bool) or not isinstance(speed, int) or not 0 <= speed <= 100:
            return f"speed {speed!r} is not an int 0..100"
    return ""


def json_text(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":"))


def status_payload() -> dict:
    return {
        "type": "status",
        "board1": boards["board1"] is not None,
        "board2": boards["board2"] is not None,
        "fw": board_fw.get("board2", ""),
    }


async def broadcast(text: str) -> None:
    for v in list(viewers):
        if v.closed:
            viewers.discard(v)
            continue
        try:
            await v.send_str(text)
        except ConnectionError:
            viewers.discard(v)


async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(VIEWER_FILE, headers={"Cache-Control": "no-store"})


async def health(request: web.Request) -> web.Response:
    age = None
    if last_telemetry_at:
        age = round(asyncio.get_running_loop().time() - last_telemetry_at, 1)
    return web.json_response({
        "status": "ok",
        "board1": boards["board1"] is not None,
        "board2": boards["board2"] is not None,
        "viewers": len(viewers),
        "last_telemetry_age_s": age,
    })


def relay_board1(payload: dict) -> dict:
    # payload's own "type":"telemetry" must not win: the hub routes on "board1".
    return {**payload, "type": "board1", "src": "board1"}


async def ws_board(request: web.Request) -> web.WebSocketResponse:
    global last_telemetry, last_telemetry_at

    board_id = request.match_info.get("board", "")
    if board_id not in BOARD_IDS:
        raise web.HTTPNotFound()

    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)

    # One slot per board id: a second connection replaces the first.
    boards[board_id] = ws
    peer = request.headers.get("CF-Connecting-IP", request.remote)
    log.info("%s connected from %s", board_id, peer)
    await broadcast(json_text(status_payload()))

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                payload = json.loads(msg.data)
            except ValueError:
                log.warning("%s: non-JSON message dropped", board_id)
                continue
            if not isinstance(payload, dict):
                continue

            kind = payload.get("type")

            if kind == "hello":
                board_fw[board_id] = str(payload.get("fw", ""))
                log.info("%s hello fw=%s", board_id, board_fw[board_id] or "?")
                await broadcast(json_text(status_payload()))
                continue

            if kind == "telemetry":
                if board_id == "board2":
                    last_telemetry = msg.data
                    last_telemetry_at = asyncio.get_running_loop().time()
                    await broadcast(msg.data)
                    continue

                missing = [f for f in B1_FIELDS if f not in payload]
                if missing:
                    log.warning("board1: bad payload (missing %s)", ",".join(missing))
                    await ws.send_str(json_text({
                        "type": "ack", "ok": False,
                        "error": "bad b1 fields", "missing": missing,
                    }))
                    continue

                hub = boards["board2"]
                if hub is None or hub.closed:
                    continue  # hub offline: drop; Board 1 retries on its own cadence
                await hub.send_str(json_text(relay_board1(payload)))
                continue

            if kind == "ack" and board_id == "board2":
                # Same ack the on-site dashboard would produce; the viewer logs it.
                await broadcast(msg.data)
    finally:
        if boards[board_id] is ws:
            boards[board_id] = None
        log.info("%s disconnected", board_id)
        await broadcast(json_text(status_payload()))

    return ws


async def ws_viewer(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    viewers.add(ws)

    peer = request.headers.get("CF-Connecting-IP", request.remote)
    log.info("viewer connected from %s (%d open)", peer, len(viewers))
    await ws.send_str(json_text(status_payload()))
    if last_telemetry:
        await ws.send_str(last_telemetry)

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                payload = json.loads(msg.data)
            except ValueError:
                continue
            if not isinstance(payload, dict) or payload.get("type") != "cmd":
                continue

            token = payload.get("token")
            if not token or not hmac.compare_digest(str(token), GATEWAY_TOKEN):
                # Silent by design: no ack, no detail an unauthenticated peer could use.
                log.warning("cmd ignored from %s: %s token",
                            peer, "missing" if not token else "wrong")
                continue

            problem = fan_cmd_problem(payload)
            if problem:
                log.warning("cmd rejected from %s: %s", peer, problem)
                await ws.send_str(json_text({
                    "type": "ack", "op": "fan", "ok": False, "error": "bad fan cmd",
                }))
                continue

            hub = boards["board2"]
            if hub is None or hub.closed:
                log.info("cmd dropped from %s: board2 offline", peer)
                continue

            # Strip the token before it reaches firmware/serial logs.
            forward = {k: v for k, v in payload.items() if k != "token"}
            await hub.send_str(json_text(forward))
            log.info("cmd forwarded: %s", json_text(forward))
    finally:
        viewers.discard(ws)
        log.info("viewer disconnected (%d open)", len(viewers))

    return ws


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/ws/viewer", ws_viewer)
    app.router.add_get("/ws/{board}", ws_board)
    return app


def load_dotenv(path: pathlib.Path) -> None:
    """Minimal .env reader so `python app/main.py` works without a wrapper."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def main() -> None:
    global GATEWAY_TOKEN
    load_dotenv(HERE.parent / ".env")
    logging.basicConfig(
        level=os.environ.get("GW_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    GATEWAY_TOKEN = os.environ.get("GW_TOKEN", "").strip()
    if not GATEWAY_TOKEN:
        raise SystemExit("GW_TOKEN is empty: set it in the .env next to compose.yaml")

    host = os.environ.get("GW_BIND", "0.0.0.0")
    port = int(os.environ.get("GW_PORT", "8091"))
    log.info("esp32-gw listening on %s:%s", host, port)
    web.run_app(create_app(), host=host, port=port, access_log=log)


if __name__ == "__main__":
    main()
