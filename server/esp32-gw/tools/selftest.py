#!/usr/bin/env python3
"""Local protocol test for esp32-gw — no hardware, no tunnel.

Starts app/main.py twice on 127.0.0.1 (18091 legacy, 18092 auth), then drives
fake boards and fake viewers over real WebSockets.

Legacy instance (no GW_AUTH_PASSWORD_HASH — must behave exactly as before):
  * viewer page served, /health ok and auth:false
  * board2 hello + telemetry reach the viewer
  * a viewer connecting late gets status, then the retained history frame
    ([ts_ms, payload] samples), then the last-telemetry snapshot
  * correct token -> cmd forwarded (token stripped) -> board ack -> viewer
  * missing / wrong token -> cmd dropped, log line, no forward
  * malformed fan cmd -> ack ok:false error "bad fan cmd", no forward
  * {"op":"ota"} -> forwarded like a fan cmd, token stripped; dropped without it
  * board "arduino" subprotocol accepted without a per-connect warning
  * board1 telemetry with missing fields -> ack "bad b1 fields", no relay
  * board1 telemetry with all fields -> relayed to board2 behind a src tag
  * board2 disconnect -> viewers get board2:false
  * /settings/notify: GET open (not configured), POST refused without login

Auth instance (login enforced):
  * no session: / -> 302 /login, WS upgrade -> 401
  * wrong password -> generic message, never the submitted values
  * correct login -> HttpOnly/SameSite cookie, / serves the viewer
  * tampered and expired cookies -> 302 /login
  * cookie-authed WS: token-less fan cmd forwarded, board ack relayed
  * X-GW-Token header upgrade (no cookie) can send cmds; a wrong one gets 401
  * cross-origin POST /login -> 403, matching Origin -> 303
  * 10 failures -> 11th attempt in the window -> 429
  * webhook settings: pre-written settings file wins over the env at startup,
    GET needs a session (401), bad URL -> 400, valid URL -> configured + hint
    + persisted, test POST fails cleanly on an unreachable webhook, clearing
    persists; the URL itself never reaches the log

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
sys.path.insert(0, str(ROOT / "app"))

from auth import SESSION_COOKIE, hash_password, sign_session  # noqa: E402

TOKEN = "selftest-token-8f3c1d"
PORT = 18091
AUTH_PORT = 18092
AUTH_EMAIL = "ops@example.test"
AUTH_PASSWORD = "selftest-password-1f7a"
SESSION_SECRET = "selftest-session-secret-9b2c"
# Shape-valid but pointing nowhere: startup precedence + runtime writes use it,
# and its POSTs must fail cleanly (never reach a real Discord channel).
SETTINGS_URL = "https://discord.com/api/webhooks/9876543210/selftesttoken"
# Set by main(): the auth instance's settings file, read back after writes.
auth_settings: pathlib.Path | None = None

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
            raise AssertionError(f"timeout waiting for frame ({label})")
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


def is_login_redirect(resp: aiohttp.ClientResponse) -> bool:
    return resp.status in (302, 303) and resp.headers.get("Location") == "/login"


async def wait_health(session: aiohttp.ClientSession, base: str,
                      log_path: pathlib.Path) -> dict:
    for _ in range(80):
        try:
            async with session.get(f"{base}/health") as r:
                if r.status == 200:
                    return await r.json()
        except aiohttp.ClientError:
            pass
        await asyncio.sleep(0.1)
    raise SystemExit(f"gateway never became healthy; log:\n{log_path.read_text()}")


async def run_legacy(base: str, wsbase: str, log_path: pathlib.Path) -> None:
    async with aiohttp.ClientSession() as session:
        health = await wait_health(session, base, log_path)
        if health.get("status") == "ok" and health.get("board2") is False:
            ok("GET /health", json.dumps(health))
        else:
            bad("GET /health", json.dumps(health))
        if health.get("auth") is False:
            ok("/health reports auth:false (legacy)")
        else:
            bad("/health reports auth:false (legacy)", json.dumps(health))

        async with session.get(f"{base}/") as r:
            body = await r.text()
            if r.status == 200 and "ESP32 Remote Ops" in body and 'caps === "turbo"' in body:
                ok("GET / serves the viewer page", f"{len(body)} bytes")
            else:
                bad("GET / serves the viewer page", f"status={r.status}")

        # --- webhook settings: readable open, writable never -----------------
        r = await session.get(f"{base}/settings/notify")
        body = await r.json()
        if r.status == 200 and body.get("configured") is False and body.get("hint") == "":
            ok("legacy GET /settings/notify is open and reports not configured")
        else:
            bad("legacy GET /settings/notify is open and reports not configured",
                f"status={r.status} body={body}")
        async with session.get(f"{base}/settings") as r:
            body = await r.text()
            if r.status == 200 and "Discord webhook" in body and 'id="whSave"' in body:
                ok("GET /settings serves the settings page (legacy is open too)",
                   f"{len(body)} bytes")
            else:
                bad("GET /settings serves the settings page (legacy is open too)",
                    f"status={r.status}")
        r = await session.post(f"{base}/settings/notify",
                               json={"url": SETTINGS_URL})
        if r.status == 403:
            ok("legacy settings POST refused (no browser credential)")
        else:
            bad("legacy settings POST refused (no browser credential)",
                f"status={r.status}")
        r = await session.post(f"{base}/settings/notify/test")
        if r.status == 403:
            ok("legacy webhook test POST refused too")
        else:
            bad("legacy webhook test POST refused too", f"status={r.status}")

        viewer = await session.ws_connect(f"{wsbase}/ws/viewer")
        status = await expect(viewer, lambda m: m.get("type") == "status", "viewer status on connect")
        if status.get("board2") is False and status.get("board1") is False:
            ok("viewer starts with both boards offline")
        else:
            bad("viewer starts with both boards offline", json.dumps(status))

        board2 = await session.ws_connect(f"{wsbase}/ws/board2", protocols=["arduino"])
        await board2.send_str(json.dumps({"type": "hello", "board": "board2", "fw": "2.0.0"}))
        status = await expect(viewer, lambda m: m.get("type") == "status" and m.get("fw") == "2.0.0",
                              "viewer sees board2 online with its fw")
        if status.get("fw") == "2.0.0":
            ok("hello fw reaches the viewer status")
        else:
            bad("hello fw reaches the viewer status", json.dumps(status))

        telemetry = {
            "type": "telemetry", "mq135": 2450, "mqScore": 82, "mqLevel": "Good",
            "soundMv": 412, "soundLoud": False, "soundDetected": True, "fanMode": "auto", "fanPercent": 0,
            "board1Online": True, "temperature": 31.5, "humidity": 62.0,
            "pir": 1, "lux": 180.0, "fw": "2.0.0",
        }
        await board2.send_str(json.dumps(telemetry))
        got = await expect(viewer, lambda m: m.get("type") == "telemetry", "telemetry board2 -> viewer")
        if got.get("temperature") == 31.5 and got.get("fw") == "2.0.0":
            ok("telemetry fields pass through unchanged")
        else:
            bad("telemetry fields pass through unchanged", json.dumps(got))

        # --- late viewer: status, then retained history, then the snapshot ----
        late = await session.ws_connect(f"{wsbase}/ws/viewer")
        await expect(late, lambda m: m.get("type") == "status", "late viewer status")
        hist = await expect(late, lambda m: m.get("type") == "history",
                            "late viewer history on connect")
        samples = hist.get("samples") or []
        if (samples and isinstance(samples[-1][0], int)
                and samples[-1][1].get("temperature") == 31.5
                and samples[-1][1].get("soundDetected") is True):
            ok("history carries [ts_ms, payload] samples", json.dumps(samples[-1])[:80])
        else:
            bad("history carries [ts_ms, payload] samples", json.dumps(hist)[:200])
        snap = await expect(late, lambda m: m.get("type") == "telemetry",
                            "late viewer snapshot after history")
        if snap.get("temperature") == 31.5:
            ok("snapshot follows history")
        else:
            bad("snapshot follows history", json.dumps(snap))
        await late.close()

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
        board1 = await session.ws_connect(f"{wsbase}/ws/board1")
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
    ):
        if needle in log_text:
            ok(label)
        else:
            bad(label, "log line not found")
    if "cmd forwarded" in log_text:
        ok("forwarded cmd logged")
    else:
        bad("forwarded cmd logged", "log line not found")
    if "AUTH DISABLED — legacy open-viewer mode" in log_text:
        ok("legacy mode logs the AUTH DISABLED warning")
    else:
        bad("legacy mode logs the AUTH DISABLED warning", "log line not found")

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


async def run_auth(base: str, wsbase: str, log_path: pathlib.Path) -> None:
    # aiohttp's default jar drops cookies for an IP host; a browser does not.
    # A jar-less client is used for the cookie probes that must not inherit login.
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session, \
            aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as raw:
        health = await wait_health(session, base, log_path)
        if health.get("status") == "ok" and health.get("auth") is True:
            ok("/health reports auth:true", json.dumps(health))
        else:
            bad("/health reports auth:true", json.dumps(health))

        async with raw.get(f"{base}/", allow_redirects=False) as r:
            if is_login_redirect(r):
                ok("GET / without session -> 302 /login", f"status={r.status}")
            else:
                bad("GET / without session -> 302 /login", f"status={r.status}")

        async with raw.get(f"{base}/login") as r:
            body = await r.text()
            if r.status == 200 and 'name="password"' in body and 'method="post"' in body:
                ok("GET /login serves the form")
            else:
                bad("GET /login serves the form", f"status={r.status}")

        try:
            await raw.ws_connect(f"{wsbase}/ws/viewer")
        except aiohttp.WSServerHandshakeError as exc:
            if exc.status == 401:
                ok("WS /ws/viewer without session -> 401", str(exc.status))
            else:
                bad("WS /ws/viewer without session -> 401", str(exc.status))
        else:
            bad("WS /ws/viewer without session -> 401", "upgrade accepted")

        # --- wrong password: one generic message ----------------------------
        r = await raw.post(f"{base}/login", data={"email": AUTH_EMAIL, "password": "nope"},
                           allow_redirects=False)
        body = await r.text()
        if (r.status == 401 and "wrong email or password" in body
                and SESSION_COOKIE not in r.headers.get("Set-Cookie", "")):
            ok("wrong password -> 401 generic message, no cookie")
        else:
            bad("wrong password -> 401 generic message, no cookie",
                f"status={r.status} cookie={r.headers.get('Set-Cookie')}")

        # --- correct login: cookie + viewer ---------------------------------
        r = await session.post(f"{base}/login",
                               data={"email": AUTH_EMAIL, "password": AUTH_PASSWORD},
                               allow_redirects=False)
        cookie_header = r.headers.get("Set-Cookie", "")
        if r.status == 303 and r.headers.get("Location") == "/":
            ok("correct login -> 303 /")
        else:
            bad("correct login -> 303 /", f"status={r.status} location={r.headers.get('Location')}")

        attrs = cookie_header.lower()
        if (cookie_header and "httponly" in attrs and "samesite=lax" in attrs
                and "max-age=2592000" in attrs and "secure" not in attrs):
            ok("session cookie is HttpOnly, SameSite=Lax, 30 days, not Secure on the bench")
        else:
            bad("session cookie is HttpOnly, SameSite=Lax, 30 days, not Secure on the bench",
                cookie_header)

        cookie = r.cookies[SESSION_COOKIE].value if SESSION_COOKIE in r.cookies else ""

        async with session.get(f"{base}/", allow_redirects=False) as r:
            body = await r.text()
            if r.status == 200 and "ESP32 Remote Ops" in body:
                ok("GET / with session serves the viewer page", f"{len(body)} bytes")
            else:
                bad("GET / with session serves the viewer page", f"status={r.status}")

        r = await raw.get(f"{base}/settings", allow_redirects=False)
        if is_login_redirect(r):
            ok("GET /settings without session -> 302 /login", f"status={r.status}")
        else:
            bad("GET /settings without session -> 302 /login", f"status={r.status}")
        async with session.get(f"{base}/settings", allow_redirects=False) as r:
            body = await r.text()
            if r.status == 200 and "Discord webhook" in body and 'id="whSave"' in body:
                ok("GET /settings with session serves the settings page",
                   f"{len(body)} bytes")
            else:
                bad("GET /settings with session serves the settings page",
                    f"status={r.status}")

        # --- discord webhook settings ---------------------------------------
        r = await raw.get(f"{base}/settings/notify")
        if r.status == 401:
            ok("GET /settings/notify without session -> 401", str(r.status))
        else:
            bad("GET /settings/notify without session -> 401", f"status={r.status}")
        r = await raw.post(f"{base}/settings/notify", json={"url": ""})
        if r.status == 401:
            ok("POST /settings/notify without session -> 401", str(r.status))
        else:
            bad("POST /settings/notify without session -> 401", f"status={r.status}")

        r = await session.get(f"{base}/settings/notify")
        body = await r.json()
        if r.status == 200 and body.get("configured") is True and body.get("hint") == "…oken":
            ok("pre-written settings file is live at startup (beats GW_DISCORD_WEBHOOK)",
               json.dumps(body))
        else:
            bad("pre-written settings file is live at startup (beats GW_DISCORD_WEBHOOK)",
                f"status={r.status} body={body}")

        r = await session.post(f"{base}/settings/notify", json={"url": SETTINGS_URL},
                               headers={"Origin": "https://evil.example"})
        if r.status == 403:
            ok("cross-origin settings POST -> 403", f"status={r.status}")
        else:
            bad("cross-origin settings POST -> 403", f"status={r.status}")

        r = await session.post(f"{base}/settings/notify", json={"nope": 1})
        if r.status == 400:
            ok("settings POST without a url field -> 400", f"status={r.status}")
        else:
            bad("settings POST without a url field -> 400", f"status={r.status}")
        r = await session.post(f"{base}/settings/notify", json={"url": "nope"})
        body = await r.json()
        if r.status == 400 and "webhook" in str(body.get("error", "")):
            ok("malformed webhook URL -> 400 with a reason", json.dumps(body))
        else:
            bad("malformed webhook URL -> 400 with a reason",
                f"status={r.status} body={body}")

        r = await session.post(f"{base}/settings/notify", json={"url": SETTINGS_URL},
                               headers={"Origin": base})
        body = await r.json()
        if (r.status == 200 and body.get("ok") is True
                and body.get("configured") is True and body.get("hint") == "…oken"):
            ok("valid webhook POST -> ok, configured, masked hint", json.dumps(body))
        else:
            bad("valid webhook POST -> ok, configured, masked hint",
                f"status={r.status} body={body}")
        data = json.loads(auth_settings.read_text())
        if data.get("discord_webhook") == SETTINGS_URL:
            ok("posted URL persisted to the settings file")
        else:
            bad("posted URL persisted to the settings file", json.dumps(data))

        r = await session.post(f"{base}/settings/notify/test", headers={"Origin": base})
        body = await r.json()
        if r.status == 200 and body.get("ok") is False and body.get("detail"):
            ok("webhook test to an unreachable URL fails cleanly", json.dumps(body))
        else:
            bad("webhook test to an unreachable URL fails cleanly",
                f"status={r.status} body={body}")

        r = await session.post(f"{base}/settings/notify", json={"url": ""},
                               headers={"Origin": base})
        body = await r.json()
        if r.status == 200 and body.get("configured") is False:
            ok("clearing the webhook -> configured false", json.dumps(body))
        else:
            bad("clearing the webhook -> configured false",
                f"status={r.status} body={body}")
        data = json.loads(auth_settings.read_text())
        if data.get("discord_webhook") == "":
            ok("cleared value persists as an empty string")
        else:
            bad("cleared value persists as an empty string", json.dumps(data))
        r = await session.post(f"{base}/settings/notify/test", headers={"Origin": base})
        if r.status == 400:
            ok("webhook test with nothing configured -> 400", f"status={r.status}")
        else:
            bad("webhook test with nothing configured -> 400", f"status={r.status}")

        # --- alert types & criteria settings ---------------------------------
        r = await raw.get(f"{base}/settings/alerts")
        if r.status == 401:
            ok("GET /settings/alerts without session -> 401", str(r.status))
        else:
            bad("GET /settings/alerts without session -> 401", f"status={r.status}")

        r = await session.get(f"{base}/settings/alerts")
        body = await r.json()
        defaults_ok = (r.status == 200
                       and sorted(body.get("kinds", []))
                       == ["ai", "board", "fan", "motion", "ota"]
                       and body.get("min_interval_s") == 10
                       and body.get("motion_rearm_s") == 30
                       and len(body.get("kinds_all", [])) == 5)
        if defaults_ok:
            ok("GET /settings/alerts reports the defaults plus kind labels",
               json.dumps(body))
        else:
            bad("GET /settings/alerts reports the defaults plus kind labels",
                f"status={r.status} body={body}")

        r = await session.post(f"{base}/settings/alerts", json={"kinds": ["nope"]},
                               headers={"Origin": base})
        body = await r.json()
        if r.status == 400 and "nope" in str(body.get("error", "")):
            ok("alert kinds POST with an unknown kind -> 400 with a reason",
               json.dumps(body))
        else:
            bad("alert kinds POST with an unknown kind -> 400 with a reason",
                f"status={r.status} body={body}")

        r = await session.post(f"{base}/settings/alerts",
                               json={"min_interval_s": 9999}, headers={"Origin": base})
        if r.status == 400:
            ok("alert criteria POST out of range -> 400", f"status={r.status}")
        else:
            bad("alert criteria POST out of range -> 400", f"status={r.status}")

        r = await session.post(f"{base}/settings/alerts",
                               json={"kinds": ["motion", "board"],
                                     "min_interval_s": 15, "motion_rearm_s": 45},
                               headers={"Origin": base})
        body = await r.json()
        if r.status == 200 and body.get("ok") is True and body.get("kinds") == [
                "motion", "board"] and body.get("min_interval_s") == 15:
            ok("valid alert settings POST -> applied live", json.dumps(body))
        else:
            bad("valid alert settings POST -> applied live",
                f"status={r.status} body={body}")

        data = json.loads(auth_settings.read_text())
        if (data.get("notify_kinds") == ["motion", "board"]
                and data.get("notify_min_interval_s") == 15
                and data.get("notify_motion_rearm_s") == 45):
            ok("alert settings persisted to the settings file", json.dumps(data))
        else:
            bad("alert settings persisted to the settings file", json.dumps(data))

        r = await session.get(f"{base}/settings/alerts")
        body = await r.json()
        if body.get("kinds") == ["motion", "board"] and body.get("motion_rearm_s") == 45:
            ok("GET /settings/alerts reflects the saved alert settings")
        else:
            bad("GET /settings/alerts reflects the saved alert settings", json.dumps(body))

        # --- tampered and expired cookies -----------------------------------
        tampered = cookie[:-4] + ("aaaa" if not cookie.endswith("aaaa") else "bbbb")
        async with raw.get(f"{base}/", cookies={SESSION_COOKIE: tampered},
                           allow_redirects=False) as r:
            if is_login_redirect(r):
                ok("tampered cookie -> 302 /login", f"status={r.status}")
            else:
                bad("tampered cookie -> 302 /login", f"status={r.status}")

        expired = sign_session(SESSION_SECRET, int(time.time()) - 60)
        async with raw.get(f"{base}/", cookies={SESSION_COOKIE: expired},
                           allow_redirects=False) as r:
            if is_login_redirect(r):
                ok("expired cookie -> 302 /login", f"status={r.status}")
            else:
                bad("expired cookie -> 302 /login", f"status={r.status}")

        # --- cookie-authed WS: a token-less cmd is forwarded ----------------
        board2 = await session.ws_connect(f"{wsbase}/ws/board2")
        await board2.send_str(json.dumps({"type": "hello", "board": "board2", "fw": "2.0.0"}))
        viewer = await session.ws_connect(f"{wsbase}/ws/viewer")   # jar carries the cookie
        await expect(viewer, lambda m: m.get("type") == "status", "cookie viewer gets status")

        await viewer.send_str(json.dumps({"type": "cmd", "op": "fan", "speed": 42}))
        cmd = await expect(board2, lambda m: m.get("type") == "cmd", "cookie cmd forwarded")
        if cmd.get("speed") == 42 and "token" not in cmd:
            ok("token-less cmd on a cookie socket reaches the board")
        else:
            bad("token-less cmd on a cookie socket reaches the board", json.dumps(cmd))

        await board2.send_str(json.dumps({"type": "ack", "op": "fan", "ok": True}))
        ack = await expect(viewer, lambda m: m.get("type") == "ack", "cookie cmd ack relayed")
        if ack.get("ok") is True:
            ok("ack relayed back to the cookie viewer")
        else:
            bad("ack relayed back to the cookie viewer", json.dumps(ack))

        # --- X-GW-Token header upgrade (no cookie) --------------------------
        header_viewer = await raw.ws_connect(f"{wsbase}/ws/viewer",
                                             headers={"X-GW-Token": TOKEN})
        await expect(header_viewer, lambda m: m.get("type") == "status", "header viewer gets status")
        await header_viewer.send_str(json.dumps({"type": "cmd", "op": "fan", "mode": "manual"}))
        hcmd = await expect(board2, lambda m: m.get("type") == "cmd" and m.get("mode") == "manual",
                            "header-auth cmd forwarded")
        if hcmd.get("mode") == "manual":
            ok("X-GW-Token upgrade can send cmds without a cookie")
        else:
            bad("X-GW-Token upgrade can send cmds without a cookie", json.dumps(hcmd))
        await header_viewer.close()

        try:
            await raw.ws_connect(f"{wsbase}/ws/viewer", headers={"X-GW-Token": "nope"})
        except aiohttp.WSServerHandshakeError as exc:
            if exc.status == 401:
                ok("WS /ws/viewer with a wrong X-GW-Token -> 401")
            else:
                bad("WS /ws/viewer with a wrong X-GW-Token -> 401", str(exc.status))
        else:
            bad("WS /ws/viewer with a wrong X-GW-Token -> 401", "upgrade accepted")

        # --- Origin checks ---------------------------------------------------
        r = await raw.post(f"{base}/login",
                           data={"email": AUTH_EMAIL, "password": AUTH_PASSWORD},
                           headers={"Origin": "https://evil.example"}, allow_redirects=False)
        if r.status == 403:
            ok("cross-origin POST /login -> 403", f"status={r.status}")
        else:
            bad("cross-origin POST /login -> 403", f"status={r.status}")

        r = await raw.post(f"{base}/login",
                           data={"email": AUTH_EMAIL, "password": AUTH_PASSWORD},
                           headers={"Origin": base}, allow_redirects=False)
        if r.status == 303:
            ok("same-origin POST /login -> 303", f"status={r.status}")
        else:
            bad("same-origin POST /login -> 303", f"status={r.status}")

        # Behind the tunnel (CF-Connecting-IP) the cookie must be Secure and the
        # Origin header mandatory; the bench path above stays plain HTTP.
        r = await raw.post(f"{base}/login",
                           data={"email": AUTH_EMAIL, "password": AUTH_PASSWORD},
                           headers={"Origin": base, "CF-Connecting-IP": "198.51.100.9"},
                           allow_redirects=False)
        if r.status == 303 and "secure" in r.headers.get("Set-Cookie", "").lower():
            ok("tunnel login sets a Secure cookie")
        else:
            bad("tunnel login sets a Secure cookie",
                f"status={r.status} cookie={r.headers.get('Set-Cookie')}")

        r = await raw.post(f"{base}/login",
                           data={"email": AUTH_EMAIL, "password": AUTH_PASSWORD},
                           headers={"CF-Connecting-IP": "198.51.100.10"},
                           allow_redirects=False)
        if r.status == 403:
            ok("tunnel POST /login without Origin -> 403", f"status={r.status}")
        else:
            bad("tunnel POST /login without Origin -> 403", f"status={r.status}")

        # --- throttle: 10 failures then 429 ---------------------------------
        statuses = []
        for _ in range(10):
            r = await raw.post(f"{base}/login", data={"email": AUTH_EMAIL, "password": "nope"},
                               allow_redirects=False)
            statuses.append(r.status)
            await r.read()
        r = await raw.post(f"{base}/login", data={"email": AUTH_EMAIL, "password": "nope"},
                           allow_redirects=False)
        if statuses == [401] * 10 and r.status == 429:
            ok("10 failed logins counted, 11th in the window -> 429")
        else:
            bad("10 failed logins counted, 11th in the window -> 429",
                f"first={statuses[:3]} last={r.status}")

        # The right password must not walk through a throttle that is already on.
        r = await raw.post(f"{base}/login",
                           data={"email": AUTH_EMAIL, "password": AUTH_PASSWORD},
                           allow_redirects=False)
        if r.status == 429:
            ok("throttle also covers a correct password in the same window")
        else:
            bad("throttle also covers a correct password in the same window", f"status={r.status}")

        await viewer.close()
        await board2.close()

    await asyncio.sleep(0.3)
    log_text = log_path.read_text()
    for needle, label in (
        ("failed login from", "failed login logged with the ip"),
        ("login ok from", "successful login logged"),
    ):
        if needle in log_text:
            ok(label)
        else:
            bad(label, "log line not found")
    # Secrets and submitted values must never reach the log.
    if (AUTH_PASSWORD not in log_text and AUTH_EMAIL not in log_text
            and SETTINGS_URL not in log_text):
        ok("no email, password or webhook URL in the log")
    else:
        bad("no email, password or webhook URL in the log", "submitted value present")
    if "Traceback" in log_text:
        bad("no traceback in auth server log", "see log")
    else:
        ok("no traceback in auth server log")


def spawn(port: int, extra_env: dict, log_file) -> subprocess.Popen:
    env = dict(os.environ, GW_TOKEN=TOKEN, GW_PORT=str(port), GW_BIND="127.0.0.1",
               # Explicit empties keep a developer's own .env (read via
               # load_dotenv) from configuring the notifier: the legacy run's
               # pir 0->1 frame would otherwise post a real "Motion detected"
               # to the real Discord channel.
               GW_DISCORD_WEBHOOK="")
    env.update(extra_env)
    return subprocess.Popen(
        [sys.executable, str(APP)],
        cwd=str(ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )


def stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def main() -> int:
    global auth_settings
    for port in (PORT, AUTH_PORT):
        if not free_port(port):
            raise SystemExit(f"port {port} is already in use")
    if not (ROOT / ".venv" / "bin" / "python").exists():
        print("note: run with the venv python (.venv/bin/python) or aiohttp must be importable")

    legacy_fd, legacy_name = tempfile.mkstemp(prefix="esp32-gw-selftest-legacy-", suffix=".log")
    auth_fd, auth_name = tempfile.mkstemp(prefix="esp32-gw-selftest-auth-", suffix=".log")
    os.close(legacy_fd)
    os.close(auth_fd)
    legacy_log = pathlib.Path(legacy_name)
    auth_log = pathlib.Path(auth_name)

    # Explicit empties keep a developer's own .env from switching modes; each
    # instance gets its own settings file so a test write never lands in the
    # repo (and the auth instance starts with one pre-written, proving the
    # settings file beats the env at startup).
    tmpdir = tempfile.mkdtemp(prefix="esp32-gw-selftest-")
    legacy_settings = pathlib.Path(tmpdir) / "legacy-settings.json"
    auth_settings = pathlib.Path(tmpdir) / "auth-settings.json"
    legacy_env = {"GW_AUTH_EMAIL": "", "GW_AUTH_PASSWORD_HASH": "", "GW_SESSION_SECRET": "",
                  "GW_SETTINGS_FILE": str(legacy_settings)}
    auth_env = {
        "GW_AUTH_EMAIL": AUTH_EMAIL,
        "GW_AUTH_PASSWORD_HASH": hash_password(AUTH_PASSWORD),
        "GW_SESSION_SECRET": SESSION_SECRET,
        "GW_SETTINGS_FILE": str(auth_settings),
    }
    # The auth instance boots with this already on disk: the startup check
    # then proves the settings file beats GW_DISCORD_WEBHOOK from .env.
    auth_settings.write_text(json.dumps({"discord_webhook": SETTINGS_URL}))

    for port, extra_env, runner, log_path in (
        (PORT, legacy_env, run_legacy, legacy_log),
        (AUTH_PORT, auth_env, run_auth, auth_log),
    ):
        with log_path.open("w") as log_file:
            proc = spawn(port, extra_env, log_file)
            try:
                asyncio.run(runner(f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}", log_path))
            finally:
                stop(proc)

    print(f"\n{checks - len(failures)}/{checks} checks passed")
    print(f"server logs: {legacy_log}\n             {auth_log}")
    if failures:
        print("failed: " + ", ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
