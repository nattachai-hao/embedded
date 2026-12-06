"""esp32-gw — outbound WebSocket relay for the ESP32 env monitor.

One public surface, reachable only through the Cloudflare tunnel:
  GET  /            viewer page (login session required when auth is on)
  GET  /login       login form          POST /login / POST /logout
  GET  /health      liveness for compose/audit
  WS   /ws/viewer   browsers: telemetry down, fan + ota cmds up
                    (cookie session, or X-GW-Token for CLI tools)
  WS   /ws/board2   the hub: telemetry up, cmds down
  WS   /ws/board1   the sender: telemetry relayed to /ws/board2

Auth is on when GW_AUTH_PASSWORD_HASH is set in the .env next to compose.yaml;
unset, the gateway keeps the legacy open-viewer mode that still takes GW_TOKEN
per cmd. GW_TOKEN is never forwarded to a board.

Discord webhook settings live on a dedicated page (session required to change):
  GET  /settings             the settings page (302 -> /login without a session)
  GET  /settings/notify      {configured, hint} — hint is a masked tail only
  POST /settings/notify      {"url": "..."} set/replace, {"url": ""} clears
  POST /settings/notify/test one synchronous probe POST
The page also edits which alert kinds are posted and their criteria:
  GET  /settings/alerts      {kinds, min_interval_s, motion_rearm_s} (+ labels)
  POST /settings/alerts      partial update; validated, persisted, applied live
Writes persist to the JSON settings file (GW_SETTINGS_FILE, default
settings.json next to compose.yaml) and take effect immediately; that file's
value wins over GW_DISCORD_WEBHOOK from .env at the next restart.
"""

import asyncio
import collections
import hmac
import json
import logging
import os
import pathlib
import re
import time
from html import escape
from typing import Optional

from aiohttp import WSMsgType, web

from auth import (Auth, FAIL_DELAY_S, SESSION_COOKIE, SESSION_TTL_S, hash_format_ok,
                  origin_ok, session_exp, sign_session)
from notify import (ALERT_KINDS, DEFAULT_MIN_INTERVAL_S, KIND_LABELS,
                    MIN_INTERVAL_RANGE_S, MOTION_REARM_RANGE_S, MOTION_REARM_S,
                    AlertState, NotifyEvent, WebhookNotifier)

HERE = pathlib.Path(__file__).resolve().parent
VIEWER_FILE = HERE / "viewer.html"
LOGIN_FILE = HERE / "login.html"
SETTINGS_FILE = HERE / "settings.html"

BOARD_IDS = ("board1", "board2")
B1_FIELDS = ("temperature", "humidity", "pir", "lux")
# The arduinoWebSockets client always offers this subprotocol. Accepting it here
# echoes it back and stops aiohttp logging "protocols don't overlap" per connect,
# which reads as an error burst on stage. No behaviour depends on it.
BOARD_PROTOCOLS = ("arduino",)
# "turbo" is not a mode every firmware has; the gateway only checks shape and
# lets the board decide, so an old build answers ack ok:false "bad fan cmd".
FAN_MODES = {"auto", "manual", "ai", "turbo"}

# Runtime settings (the viewer's webhook card writes here). The file holds a
# bearer secret, so it is git-ignored like .env; in the container it is a
# mounted ./state directory (see compose.yaml) so it survives a recreate.
SETTINGS_KEY_WEBHOOK = "discord_webhook"
# Which alert kinds are posted and the two criteria knobs (seconds). Same
# file/precedence as the webhook: the page's saved value wins over .env.
SETTINGS_KEY_KINDS = "notify_kinds"
SETTINGS_KEY_MIN_INTERVAL = "notify_min_interval_s"
SETTINGS_KEY_MOTION_REARM = "notify_motion_rearm_s"
settings_path: Optional[pathlib.Path] = None
# Shape check, not a reachability check: a save with a typo must fail here,
# not post garbage to whatever the string points at.
WEBHOOK_RE = re.compile(
    r"^https://(?:discord\.com|discordapp\.com)/api/webhooks/\d+/[A-Za-z0-9_-]+/?$")

boards: dict[str, Optional[web.WebSocketResponse]] = {b: None for b in BOARD_IDS}
board_fw: dict[str, str] = {}
viewers: set[web.WebSocketResponse] = set()
last_telemetry: Optional[str] = None
last_telemetry_at = 0.0
# Board 2 telemetry is ~1 Hz, so this is the last ~30 min (in memory only,
# gone on restart). A viewer that connects late gets it as one "history"
# frame so its charts don't start empty — see ws_viewer / viewer.html.
HISTORY_MAX = 1800
telemetry_history: collections.deque = collections.deque(maxlen=HISTORY_MAX)
GATEWAY_TOKEN = ""
alerts = AlertState()
notifier: Optional[WebhookNotifier] = None
# Filled by main(); enabled=False keeps the legacy no-login behaviour.
auth = Auth()

log = logging.getLogger("esp32-gw")


def client_ip(request: web.Request) -> str:
    """Tunnel always sets CF-Connecting-IP; on the bench it is the socket peer."""
    return request.headers.get("CF-Connecting-IP") or request.remote or "unknown"


def behind_tunnel(request: web.Request) -> bool:
    # Same signal drives the Secure cookie flag and the required Origin check.
    return "CF-Connecting-IP" in request.headers


def token_ok(candidate: object) -> bool:
    return bool(candidate) and hmac.compare_digest(str(candidate).encode(),
                                                   GATEWAY_TOKEN.encode())


def fan_cmd_problem(msg: dict) -> str:
    """Shape check only; returns a reason string when the cmd is unusable."""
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


def cmd_problem(msg: dict) -> str:
    """Route a cmd by op: fan cmds are shape-checked, an ota check needs no payload."""
    op = msg.get("op")
    if op == "fan":
        return fan_cmd_problem(msg)
    if op == "ota":
        return ""
    return f"unknown op {op!r}"


def json_text(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":"))


def send_alerts(events: list[NotifyEvent]) -> None:
    """Hand detected transitions to the notifier; a no-op when unconfigured."""
    for ev in events:
        if notifier is not None:
            notifier.emit(ev)


def status_payload() -> dict:
    # fw1/fw2 are last-seen values from each board's hello; the viewer only
    # renders the one whose board flag is true, so a stale cache never shows live.
    return {
        "type": "status",
        "board1": boards["board1"] is not None,
        "board2": boards["board2"] is not None,
        "fw": board_fw.get("board2", ""),
        "fw1": board_fw.get("board1", ""),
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


def login_page(error: str = "") -> str:
    return LOGIN_FILE.read_text().replace("<!--error-->", escape(error))


def session_ok(request: web.Request) -> Optional[int]:
    """Expiry of the request's session cookie, or None when absent/invalid."""
    if not auth.enabled:
        return None
    return session_exp(auth.secret, request.cookies.get(SESSION_COOKIE, ""))


async def index(request: web.Request) -> web.Response:
    if auth.enabled and session_ok(request) is None:
        raise web.HTTPFound("/login")
    return web.FileResponse(VIEWER_FILE, headers={"Cache-Control": "no-store"})


async def settings_page(request: web.Request) -> web.Response:
    """The dedicated Discord webhook settings page; same session rule as /."""
    if auth.enabled and session_ok(request) is None:
        raise web.HTTPFound("/login")
    return web.FileResponse(SETTINGS_FILE, headers={"Cache-Control": "no-store"})


async def login_get(request: web.Request) -> web.Response:
    if not auth.enabled or session_ok(request) is not None:
        raise web.HTTPFound("/")
    return web.Response(text=login_page(), content_type="text/html",
                        headers={"Cache-Control": "no-store"})


async def login_post(request: web.Request) -> web.Response:
    if not auth.enabled:
        raise web.HTTPFound("/")
    if not origin_ok(request.headers.get("Origin"), request.host, behind_tunnel(request)):
        log.warning("login refused from %s: cross-origin", client_ip(request))
        raise web.HTTPForbidden(text="cross-origin request")

    ip = client_ip(request)
    if auth.throttled(ip):
        return web.Response(status=429, text=login_page("too many attempts — try again later"),
                            content_type="text/html")

    form = await request.post()
    email = str(form.get("email", ""))
    password = str(form.get("password", ""))
    if not auth.check(email, password):
        auth.note_failure(ip)
        await asyncio.sleep(FAIL_DELAY_S)   # also flattens wrong-email vs wrong-password timing
        # Never log the submitted email/password: this line is the whole record.
        log.warning("failed login from %s", ip)
        return web.Response(status=401, text=login_page("wrong email or password"),
                            content_type="text/html")

    auth.note_success(ip)
    log.info("login ok from %s", ip)
    resp = web.Response(status=303, headers={"Location": "/"})
    resp.set_cookie(SESSION_COOKIE,
                    sign_session(auth.secret, int(time.time()) + SESSION_TTL_S),
                    max_age=SESSION_TTL_S, path="/", httponly=True, samesite="Lax",
                    secure=behind_tunnel(request))
    return resp


async def logout_post(request: web.Request) -> web.Response:
    if not origin_ok(request.headers.get("Origin"), request.host, behind_tunnel(request)):
        raise web.HTTPForbidden(text="cross-origin request")
    resp = web.Response(status=303, headers={"Location": "/login"})
    resp.set_cookie(SESSION_COOKIE, "", max_age=0, path="/", httponly=True,
                    samesite="Lax", secure=behind_tunnel(request))
    return resp


async def health(request: web.Request) -> web.Response:
    age = None
    if last_telemetry_at:
        age = round(asyncio.get_running_loop().time() - last_telemetry_at, 1)
    return web.json_response({
        "status": "ok",
        "auth": auth.enabled,   # the viewer picks login vs legacy token box from this
        "board1": boards["board1"] is not None,
        "board2": boards["board2"] is not None,
        "viewers": len(viewers),
        "last_telemetry_age_s": age,
    })


def relay_board1(payload: dict) -> dict:
    # payload's own "type":"telemetry" must not win: the hub routes on "board1".
    return {**payload, "type": "board1", "src": "board1"}


def load_settings() -> dict:
    """The settings file is optional and corrupt-tolerant: a bad file must not
    take the gateway down."""
    if settings_path is None or not settings_path.exists():
        return {}
    try:
        data = json.loads(settings_path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        log.warning("settings file unreadable; ignoring it")
        return {}


def save_settings(update: dict) -> None:
    """Merge one update into the settings file (atomic replace, 0600)."""
    if settings_path is None:
        raise RuntimeError("settings file path is not configured")
    data = load_settings()
    data.update(update)
    tmp = settings_path.with_name(settings_path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, settings_path)


def webhook_hint(url: str) -> str:
    """Identification without disclosure: the last 4 chars of the token."""
    tail = url.rstrip("/").split("/")[-1]
    return f"…{tail[-4:]}" if len(tail) >= 4 else "…"


def notify_status() -> dict:
    enabled = notifier is not None and notifier.enabled
    return {
        "configured": enabled,
        "hint": webhook_hint(notifier.url) if enabled else "",
    }


def settings_write_guard(request: web.Request) -> Optional[web.Response]:
    """Sessions write settings; legacy mode has no browser credential, so a
    page POST there is refused for the same reason legacy cmds are dropped."""
    if auth.enabled:
        if session_ok(request) is None:
            return web.json_response({"error": "login required"}, status=401)
    else:
        return web.json_response(
            {"error": "login is disabled on this gateway; enable GW_AUTH_* to "
                      "change settings from the page"}, status=403)
    if not origin_ok(request.headers.get("Origin"), request.host, behind_tunnel(request)):
        log.warning("settings write refused from %s: cross-origin", client_ip(request))
        return web.json_response({"error": "cross-origin request"}, status=403)
    return None


async def notify_settings_get(request: web.Request) -> web.Response:
    if auth.enabled and session_ok(request) is None:
        return web.json_response({"error": "login required"}, status=401)
    return web.json_response(notify_status())


async def notify_settings_post(request: web.Request) -> web.Response:
    guard = settings_write_guard(request)
    if guard is not None:
        return guard
    try:
        msg = await request.json()
    except ValueError:
        return web.json_response({"error": "body must be JSON"}, status=400)
    if not isinstance(msg, dict) or not isinstance(msg.get("url"), str):
        return web.json_response({"error": "missing url"}, status=400)
    url = msg["url"].strip()
    if url:
        if len(url) > 2048 or not WEBHOOK_RE.match(url):
            return web.json_response(
                {"error": "not a Discord webhook URL — expected "
                          "https://discord.com/api/webhooks/<id>/<token>"},
                status=400)
    try:
        save_settings({SETTINGS_KEY_WEBHOOK: url})
    except OSError as exc:
        log.warning("settings save failed: %s", type(exc).__name__)
        return web.json_response(
            {"error": "could not save the settings file"}, status=500)
    notifier.set_url(url)
    log.info("discord webhook %s from the viewer",
             "set" if url else "cleared")
    status = notify_status()
    status["ok"] = True
    return web.json_response(status)


async def notify_test_post(request: web.Request) -> web.Response:
    guard = settings_write_guard(request)
    if guard is not None:
        return guard
    if notifier is None or not notifier.enabled:
        return web.json_response({"error": "no webhook configured"}, status=400)
    ok, detail = await asyncio.to_thread(notifier.send_test)
    return web.json_response({"ok": ok, "detail": detail})


def alert_status() -> dict:
    """What the settings page's alert card shows: kinds + criteria in force."""
    return {
        "kinds": notifier.kinds if notifier else set(ALERT_KINDS),
        "kinds_all": [{"id": k, "label": KIND_LABELS[k]} for k in ALERT_KINDS],
        "min_interval_s": notifier.min_interval_s if notifier else DEFAULT_MIN_INTERVAL_S,
        "motion_rearm_s": alerts.motion_rearm_s,
    }


def kinds_problem(value: object) -> str:
    """Reason string when a kinds value is unusable; '' when fine."""
    if not isinstance(value, list) or not value:
        return "kinds must be a non-empty list"
    bad = [k for k in value if not isinstance(k, str) or k not in ALERT_KINDS]
    if bad:
        return f"unknown alert kind(s): {', '.join(map(str, bad))}"
    return ""


def seconds_problem(value: object, lo: float, hi: float) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "must be a number of seconds"
    if not lo <= value <= hi:
        return f"must be between {lo:g} and {hi:g} seconds"
    return ""


def apply_alert_settings(kinds: set[str] | None = None,
                         min_interval_s: float | None = None,
                         motion_rearm_s: float | None = None) -> None:
    """Push validated values into the live objects; None leaves a knob alone."""
    if kinds is not None and notifier is not None:
        notifier.set_kinds(kinds)
    if min_interval_s is not None and notifier is not None:
        notifier.set_min_interval_s(min_interval_s)
    if motion_rearm_s is not None:
        alerts.set_motion_rearm_s(motion_rearm_s)


def load_alert_settings(settings: dict) -> None:
    """Boot-time precedence: a value in the settings file wins over defaults.

    Corrupt values fall back to the defaults (the file is corrupt-tolerant by
    design; the page writes only validated ones).
    """
    lo, hi = MIN_INTERVAL_RANGE_S
    kinds = settings.get(SETTINGS_KEY_KINDS)
    interval = settings.get(SETTINGS_KEY_MIN_INTERVAL, DEFAULT_MIN_INTERVAL_S)
    rearm = settings.get(SETTINGS_KEY_MOTION_REARM, MOTION_REARM_S)
    if kinds_problem(kinds):
        kinds = list(ALERT_KINDS)
    if seconds_problem(interval, lo, hi):
        interval = DEFAULT_MIN_INTERVAL_S
    if seconds_problem(rearm, *MOTION_REARM_RANGE_S):
        rearm = MOTION_REARM_S
    apply_alert_settings(set(kinds), float(interval), float(rearm))


async def alert_settings_get(request: web.Request) -> web.Response:
    if auth.enabled and session_ok(request) is None:
        return web.json_response({"error": "login required"}, status=401)
    status = alert_status()
    status["kinds"] = sorted(status["kinds"], key=ALERT_KINDS.index)
    return web.json_response(status)


async def alert_settings_post(request: web.Request) -> web.Response:
    guard = settings_write_guard(request)
    if guard is not None:
        return guard
    try:
        msg = await request.json()
    except ValueError:
        return web.json_response({"error": "body must be JSON"}, status=400)
    if not isinstance(msg, dict):
        return web.json_response({"error": "body must be a JSON object"}, status=400)

    update: dict = {}
    if "kinds" in msg:
        if (err := kinds_problem(msg["kinds"])):
            return web.json_response({"error": err}, status=400)
        update[SETTINGS_KEY_KINDS] = sorted(msg["kinds"], key=ALERT_KINDS.index)
    if "min_interval_s" in msg:
        if (err := seconds_problem(msg["min_interval_s"], *MIN_INTERVAL_RANGE_S)):
            return web.json_response({"error": f"min_interval_s {err}"}, status=400)
        update[SETTINGS_KEY_MIN_INTERVAL] = msg["min_interval_s"]
    if "motion_rearm_s" in msg:
        if (err := seconds_problem(msg["motion_rearm_s"], *MOTION_REARM_RANGE_S)):
            return web.json_response({"error": f"motion_rearm_s {err}"}, status=400)
        update[SETTINGS_KEY_MOTION_REARM] = msg["motion_rearm_s"]
    if not update:
        return web.json_response(
            {"error": "nothing to update — send kinds, min_interval_s and/or "
                      "motion_rearm_s"}, status=400)

    try:
        save_settings(update)
    except OSError as exc:
        log.warning("settings save failed: %s", type(exc).__name__)
        return web.json_response(
            {"error": "could not save the settings file"}, status=500)

    apply_alert_settings(
        set(update[SETTINGS_KEY_KINDS]) if SETTINGS_KEY_KINDS in update else None,
        update.get(SETTINGS_KEY_MIN_INTERVAL),
        update.get(SETTINGS_KEY_MOTION_REARM),
    )
    log.info("alert settings updated from the viewer: %s", ", ".join(sorted(update)))
    status = alert_status()
    status["kinds"] = sorted(status["kinds"], key=ALERT_KINDS.index)
    status["ok"] = True
    return web.json_response(status)


async def ws_board(request: web.Request) -> web.WebSocketResponse:
    global last_telemetry, last_telemetry_at

    board_id = request.match_info.get("board", "")
    if board_id not in BOARD_IDS:
        raise web.HTTPNotFound()

    ws = web.WebSocketResponse(heartbeat=30, protocols=BOARD_PROTOCOLS)
    await ws.prepare(request)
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
                send_alerts(alerts.on_hello(board_id, board_fw[board_id]))
                continue

            if kind == "telemetry":
                if board_id == "board2":
                    last_telemetry = msg.data
                    last_telemetry_at = asyncio.get_running_loop().time()
                    telemetry_history.append([int(time.time() * 1000), payload])
                    await broadcast(msg.data)
                    send_alerts(alerts.update(payload))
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
        # A newer connection for this board id wins; the replaced socket must
        # not announce an offline that is not true.
        replaced = boards[board_id] is not None and boards[board_id] is not ws
        if boards[board_id] is ws:
            boards[board_id] = None
        log.info("%s disconnected", board_id)
        await broadcast(json_text(status_payload()))
        if not replaced:
            send_alerts(alerts.on_disconnect(board_id))

    return ws


async def _close_at(ws: web.WebSocketResponse, exp: int, peer: str) -> None:
    """A session cookie is only checked on upgrade; expire a live socket too."""
    try:
        await asyncio.sleep(max(0.0, exp - time.time()))
        log.info("viewer session expired for %s", peer)
        await ws.close(code=4001, message=b"session expired")
    except asyncio.CancelledError:
        pass


async def ws_viewer(request: web.Request) -> web.WebSocketResponse:
    peer = client_ip(request)
    exp = session_ok(request)
    sock_auth = exp is not None
    # Header credential is for CLI tools (a browser cannot set WS headers).
    if not sock_auth and token_ok(request.headers.get("X-GW-Token")):
        sock_auth = True
    if auth.enabled and not sock_auth:
        # Refuse before the upgrade so the browser sees a plain 401.
        raise web.HTTPUnauthorized(text="login required")

    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    viewers.add(ws)
    expiry = asyncio.create_task(_close_at(ws, exp, peer)) if exp is not None else None

    log.info("viewer connected from %s (%d open)%s", peer, len(viewers),
             "" if sock_auth else " [legacy: per-cmd token]")
    await ws.send_str(json_text(status_payload()))
    if telemetry_history:
        await ws.send_str(json_text({
            "type": "history",
            "samples": list(telemetry_history),
        }))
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
            # An authenticated socket needs no per-cmd token; legacy mode and
            # CLI tools without the header still use the GW_TOKEN path.
            if not sock_auth and not token_ok(token):
                # Silent by design: no ack, no detail an unauthenticated peer could use.
                log.warning("cmd ignored from %s: %s token",
                            peer, "missing" if not token else "wrong")
                continue

            problem = cmd_problem(payload)
            if problem:
                log.warning("cmd rejected from %s: %s", peer, problem)
                await ws.send_str(json_text({
                    "type": "ack", "op": str(payload.get("op", "")), "ok": False,
                    "error": "bad fan cmd" if payload.get("op") == "fan" else "bad cmd",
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
        if expiry is not None:
            expiry.cancel()
        viewers.discard(ws)
        log.info("viewer disconnected (%d open)", len(viewers))

    return ws


async def close_notifier(app: web.Application) -> None:
    if notifier is not None:
        notifier.close()


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/settings", settings_page)
    app.router.add_get("/login", login_get)
    app.router.add_post("/login", login_post)
    app.router.add_post("/logout", logout_post)
    app.router.add_get("/health", health)
    app.router.add_get("/settings/notify", notify_settings_get)
    app.router.add_post("/settings/notify", notify_settings_post)
    app.router.add_post("/settings/notify/test", notify_test_post)
    app.router.add_get("/settings/alerts", alert_settings_get)
    app.router.add_post("/settings/alerts", alert_settings_post)
    app.router.add_get("/ws/viewer", ws_viewer)
    app.router.add_get("/ws/{board}", ws_board)
    app.on_cleanup.append(close_notifier)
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
    global GATEWAY_TOKEN, notifier, auth, settings_path
    load_dotenv(HERE.parent / ".env")
    logging.basicConfig(
        level=os.environ.get("GW_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    GATEWAY_TOKEN = os.environ.get("GW_TOKEN", "").strip()
    if not GATEWAY_TOKEN:
        raise SystemExit("GW_TOKEN is empty: set it in the .env next to compose.yaml")

    # Fail closed: a hash with no id/secret would lock everyone out silently.
    auth = Auth(
        email=os.environ.get("GW_AUTH_EMAIL", "").strip(),
        password_hash=os.environ.get("GW_AUTH_PASSWORD_HASH", "").strip(),
        secret=os.environ.get("GW_SESSION_SECRET", "").strip(),
    )
    if auth.enabled:
        missing = [name for name, value in (("GW_AUTH_EMAIL", auth.email),
                                            ("GW_SESSION_SECRET", auth.secret)) if not value]
        if missing:
            raise SystemExit(f"GW_AUTH_PASSWORD_HASH is set but {', '.join(missing)} is "
                             "missing: refusing to start")
        if not hash_format_ok(auth.password_hash):
            raise SystemExit("GW_AUTH_PASSWORD_HASH is not scrypt$N$r$p$salt$hash: "
                             "generate it with python3 app/hash_password.py")
        log.info("viewer login enabled")
    else:
        log.warning("AUTH DISABLED — legacy open-viewer mode (set GW_AUTH_PASSWORD_HASH "
                    "to require login)")

    # Runtime settings file: where the viewer's webhook card persists. In the
    # container this is the mounted ./state dir (compose.yaml); on the bench
    # it is the settings.json next to compose.yaml. Both are git-ignored.
    sp = os.environ.get("GW_SETTINGS_FILE", "").strip()
    settings_path = pathlib.Path(sp) if sp else HERE.parent / "settings.json"

    # Precedence: an explicit value from the settings file (set on the page,
    # "" = deliberately cleared there) wins over GW_DISCORD_WEBHOOK from .env,
    # which stays the bootstrap default for an install that never opened the
    # settings card. The URL is a secret: never logged, only the source is.
    settings = load_settings()
    if SETTINGS_KEY_WEBHOOK in settings:
        url = str(settings.get(SETTINGS_KEY_WEBHOOK) or "").strip()
        source = f"settings file {settings_path.name}"
    else:
        url = os.environ.get("GW_DISCORD_WEBHOOK", "").strip()
        source = "GW_DISCORD_WEBHOOK"
    notifier = WebhookNotifier(url)
    log.info("discord webhook %s (%s)",
             f"configured from {source}" if url else "not configured", source)

    # Alert kinds and criteria: defaults first, then whatever the settings
    # file holds (it only ever gets validated values from the page).
    load_alert_settings(settings)
    log.info("alert kinds: %s · min interval %.0fs · motion re-arm %.0fs",
             "+".join(sorted(notifier.kinds, key=ALERT_KINDS.index)) or "none",
             notifier.min_interval_s, alerts.motion_rearm_s)

    host = os.environ.get("GW_BIND", "0.0.0.0")
    port = int(os.environ.get("GW_PORT", "8091"))
    log.info("esp32-gw listening on %s:%s", host, port)
    web.run_app(create_app(), host=host, port=port, access_log=log)


if __name__ == "__main__":
    main()
