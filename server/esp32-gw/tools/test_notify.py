#!/usr/bin/env python3
"""Offline test for app/notify.py — no aiohttp, no boards, no tunnel.

Spins up a fake Discord endpoint on an ephemeral 127.0.0.1 port and drives
AlertState + WebhookNotifier exactly the way app/main.py does, then checks:

  * first motion (pir 0 -> 1) posts once, with the expected content
  * repeated pir=1 frames post nothing more (state, not rate limiting)
  * a fan mode change and an AI decision change each post once
  * firmware change posts on the *second* hello, never the first
  * a board disconnect posts once
  * an unset webhook URL is a pure no-op
  * HTTP 500 is retried, and the retry succeeds
  * the webhook URL never appears in a log line
  * set_url() swaps webhooks at runtime; set_url("") disables again
  * send_test() posts synchronously and reports delivered / clean no

Usage: python3 tools/test_notify.py
"""

import json
import logging
import os
import pathlib
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

from notify import AlertState, NotifyEvent, WebhookNotifier  # noqa: E402

# Keep urllib off any proxy the shell happens to export; 127.0.0.1 must be direct.
os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
os.environ["no_proxy"] = "127.0.0.1,localhost"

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


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        ok(label, detail)
    else:
        bad(label, detail)


class FakeDiscord:
    """Minimal stand-in for one Discord channel webhook."""

    def __init__(self, statuses: list[int] | None = None) -> None:
        self.requests: list[str] = []          # every POST body, in order
        self.user_agents: list[str] = []       # every POST User-Agent, in order
        self.posts: list[str] = []             # bodies accepted with 2xx
        self.statuses = list(statuses or [])
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (http.server API)
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length).decode("utf-8", "replace")
                outer.requests.append(raw)
                outer.user_agents.append(self.headers.get("User-Agent", ""))
                status = outer.statuses.pop(0) if outer.statuses else 200
                if 200 <= status < 300:
                    try:
                        outer.posts.append(json.loads(raw)["content"])
                    except (ValueError, KeyError):
                        outer.posts.append(raw)
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args) -> None:  # silence the request log
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/webhook"
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, name="fake-discord", daemon=True)

    def __enter__(self) -> "FakeDiscord":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


def wait_until(pred, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def apply(state: AlertState, notifier: WebhookNotifier, payload: dict) -> int:
    events = state.update(payload)
    for ev in events:
        notifier.emit(ev)
    return len(events)


def main() -> int:
    log_text: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log_text.append(record.getMessage())

    notify_log = logging.getLogger("esp32-gw.notify")
    handler = Capture()
    notify_log.addHandler(handler)
    notify_log.setLevel(logging.DEBUG)

    with FakeDiscord() as discord:
        notifier = WebhookNotifier(
            discord.url, min_interval_s=0, retries=2, retry_backoff_s=0.005)
        state = AlertState()

        base = {
            "type": "telemetry", "temperature": 31.5, "humidity": 62.0,
            "pir": 0, "lux": 180.0, "fanMode": "auto", "fanPercent": 0,
            "aiDecision": "off", "board1Online": True, "fw": "2.0.0",
        }

        # --- baseline frame is silent -------------------------------------
        n = apply(state, notifier, base)
        time.sleep(0.2)
        check("first telemetry frame is a silent baseline",
              n == 0 and discord.requests == [], f"{n} events, {len(discord.requests)} posts")

        # --- motion 0 -> 1 -------------------------------------------------
        n = apply(state, notifier, {**base, "pir": 1})
        got = wait_until(lambda: len(discord.posts) == 1)
        check("motion 0->1 produces exactly one POST", n == 1 and got,
              f"{n} events, posts={discord.posts}")
        check("motion POST carries the expected content",
              discord.posts[:1] == ["Motion detected (Board 1 PIR)"],
              f"{discord.posts[:1]}")

        # --- repeated pir=1 frames: no state change, no posts --------------
        for _ in range(5):
            apply(state, notifier, {**base, "pir": 1})
        time.sleep(0.25)
        check("repeated pir=1 frames produce no more POSTs",
              len(discord.requests) == 1, f"{len(discord.requests)} requests")

        # --- fan mode change ----------------------------------------------
        n = apply(state, notifier, {**base, "pir": 1, "fanMode": "manual"})
        wait_until(lambda: len(discord.posts) == 2)
        check("fan mode change produces one POST",
              n == 1 and discord.posts[-1:] == ["Fan mode: manual"],
              f"{n} events, {discord.posts[-1:]}")

        # --- AI decision change -------------------------------------------
        n = apply(state, notifier, {**base, "pir": 1, "fanMode": "manual",
                                    "aiDecision": "on"})
        wait_until(lambda: len(discord.posts) == 3)
        check("AI decision change produces one POST",
              n == 1 and discord.posts[-1:] == ["AI decision: on"],
              f"{n} events, {discord.posts[-1:]}")

        n = apply(state, notifier, {**base, "pir": 1, "fanMode": "manual",
                                    "aiDecision": "on"})
        time.sleep(0.2)
        check("unchanged AI decision posts nothing", n == 0 and len(discord.requests) == 3,
              f"{n} events, {len(discord.requests)} requests")

        # --- firmware: first hello silent, changed fw posts ----------------
        first = state.on_hello("board2", "2.0.0")
        check("first hello is not an OTA event", first == [], f"{first}")
        second = state.on_hello("board2", "2.1.0")
        for ev in second:
            notifier.emit(ev)
        wait_until(lambda: len(discord.posts) == 4)
        check("firmware change on the second hello produces one POST",
              len(second) == 1 and second[0].text == "board2 firmware now 2.1.0"
              and discord.posts[-1:] == ["board2 firmware now 2.1.0"],
              f"{[e.text for e in second]}, {discord.posts[-1:]}")

        same = state.on_hello("board2", "2.1.0")
        time.sleep(0.2)
        check("repeated hello with the same fw posts nothing",
              same == [] and len(discord.requests) == 4, f"{same}")

        # --- disconnect ----------------------------------------------------
        dis = state.on_disconnect("board2")
        for ev in dis:
            notifier.emit(ev)
        wait_until(lambda: len(discord.posts) == 5)
        check("disconnect produces one POST",
              len(dis) == 1 and discord.posts[-1:] == ["board2 disconnected"],
              f"{[e.text for e in dis]}, {discord.posts[-1:]}")

        check("all expected alerts posted in order", discord.posts == [
            "Motion detected (Board 1 PIR)",
            "Fan mode: manual",
            "AI decision: on",
            "board2 firmware now 2.1.0",
            "board2 disconnected",
        ], f"{discord.posts}")

        notifier.close()

        # --- disabled notifier is a no-op ----------------------------------
        requests_before = len(discord.requests)
        off_state = AlertState()
        off = WebhookNotifier("", min_interval_s=0)
        off_events = off_state.update({**base, "pir": 1})
        emitted = [off.emit(ev) for ev in off_events]
        time.sleep(0.2)
        check("empty webhook URL emits nothing and posts nothing",
              not off.enabled and emitted == [False]
              and len(discord.requests) == requests_before,
              f"enabled={off.enabled} emitted={emitted} "
              f"requests={len(discord.requests) - requests_before}")
        off.close()

        # --- the UA survives: Discord bans the default Python-urllib one ---
        check("every POST carries a non-default User-Agent",
              discord.user_agents
              and all(ua and "python-urllib" not in ua.lower()
                      for ua in discord.user_agents),
              f"{len(discord.user_agents)} POSTs, UAs={sorted(set(discord.user_agents))}")

    # --- motion flap is one episode, re-armed only after real quiet ---------
    with FakeDiscord() as flap:
        fstate = AlertState(motion_rearm_s=0.05)
        fnotifier = WebhookNotifier(flap.url, min_interval_s=0)
        # 0-blips between pir=1 frames are the same person still moving
        n_flap = 0
        for pir in (1, 0, 1, 0, 1, 1, 0, 1):
            n_flap += apply(fstate, fnotifier, {"board1Online": True, "pir": pir})
        wait_until(lambda: len(flap.posts) >= 1)
        check("motion flap within the rearm window posts once",
              n_flap == 1 and flap.posts == ["Motion detected (Board 1 PIR)"],
              f"{n_flap} events, posts={flap.posts}")
        n2 = apply(fstate, fnotifier, {"board1Online": True, "pir": 0})
        time.sleep(0.08)  # quiet for >= rearm window (frames every ~0.5 s in prod)
        n2b = apply(fstate, fnotifier, {"board1Online": True, "pir": 0})
        n3 = apply(fstate, fnotifier, {"board1Online": True, "pir": 1})
        wait_until(lambda: len(flap.posts) == 2)
        check("motion re-announces after the quiet window",
              n2 == 0 and n2b == 0 and n3 == 1,
              f"quiet={n2} close={n2b} rearm={n3} posts={flap.posts}")
        fnotifier.close()

    # --- a 500 is retried ---------------------------------------------------
    with FakeDiscord(statuses=[500, 200]) as flaky:
        retrying = WebhookNotifier(
            flaky.url, min_interval_s=0, retries=2, retry_backoff_s=0.005)
        retrying.emit(NotifyEvent("motion", "retry me", "motion", time.time()))
        got = wait_until(lambda: len(flaky.posts) == 1)
        retrying.close()
        check("HTTP 500 is retried and the retry lands",
              got and len(flaky.requests) == 2 and flaky.posts == ["retry me"],
              f"requests={len(flaky.requests)} posts={flaky.posts}")

    # --- the rate limit collapses a flap into one POST ----------------------
    with FakeDiscord() as limited:
        limiter = WebhookNotifier(limited.url, min_interval_s=10, retries=0)
        limiter.emit(NotifyEvent("motion", "first", "motion", time.time()))
        limiter.emit(NotifyEvent("motion", "second", "motion", time.time()))
        wait_until(lambda: len(limited.posts) >= 1)
        time.sleep(0.3)
        limiter.close()
        check("same dedupe key inside min_interval_s posts once",
              len(limited.requests) == 1 and limited.posts == ["first"],
              f"requests={len(limited.requests)} posts={limited.posts}")

    # --- close() flushes what was already accepted --------------------------
    with FakeDiscord() as last:
        flushing = WebhookNotifier(last.url, min_interval_s=0, retries=0)
        flushing.emit(NotifyEvent("ota", "queued then closed", "fw:board2", time.time()))
        flushing.close()
        got = wait_until(lambda: last.posts == ["queued then closed"])
        check("close() drains the queue before the worker exits", got,
              f"posts={last.posts}")

    # --- runtime swap: set_url moves the webhook, send_test probes it -------
    with FakeDiscord() as first, FakeDiscord() as second:
        swapper = WebhookNotifier(first.url, min_interval_s=0, retries=0)
        swapper.emit(NotifyEvent("motion", "before swap", "motion", time.time()))
        got = wait_until(lambda: first.posts == ["before swap"])
        swapper.set_url(second.url)
        swapper.emit(NotifyEvent("motion", "after swap", "motion", time.time()))
        got2 = wait_until(lambda: second.posts == ["after swap"])
        time.sleep(0.2)
        check("set_url stops the old webhook and starts the new one",
              got and got2 and first.posts == ["before swap"]
              and second.posts == ["after swap"],
              f"first={first.posts} second={second.posts}")
        test_ok, detail = swapper.send_test("ping")
        check("send_test posts synchronously and reports delivered",
              test_ok and detail == "delivered"
              and second.posts == ["after swap", "ping"],
              f"detail={detail} posts={second.posts}")
        swapper.set_url("")
        check("set_url('') disables the notifier",
              not swapper.enabled
              and swapper.emit(
                  NotifyEvent("motion", "dropped", "motion", time.time())) is False)
        off_ok, off_detail = swapper.send_test()
        check("send_test without a webhook is a clean no",
              off_ok is False and off_detail == "no webhook configured",
              f"{off_ok}, {off_detail}")
        swapper.close()

    # --- alert kinds: only enabled kinds are posted --------------------------
    with FakeDiscord() as kinds_disc:
        kind_notifier = WebhookNotifier(
            kinds_disc.url, min_interval_s=0, retries=0, kinds={"fan"})
        kind_notifier.emit(NotifyEvent("motion", "motion suppressed", "motion",
                                       time.time()))
        # on_disconnect uses kind "board"/"board1"; both collapse to "board".
        kind_notifier.emit(NotifyEvent("board1", "board suppressed", "board1-down",
                                       time.time()))
        kind_notifier.emit(NotifyEvent("fan", "fan posted", "fan", time.time()))
        got = wait_until(lambda: kinds_disc.posts == ["fan posted"])
        time.sleep(0.2)
        kind_notifier.close()
        check("emit drops kinds outside the configured set (board1 -> board)",
              got and kinds_disc.posts == ["fan posted"]
              and kind_notifier.kinds == {"fan"},
              f"posts={kinds_disc.posts} kinds={sorted(kind_notifier.kinds)}")

        kind_notifier.set_kinds({"motion", "board", "ota"})
        check("set_kinds applies a new set at runtime",
              kind_notifier.kinds == {"motion", "board", "ota"}
              and kind_notifier.emit(NotifyEvent("fan", "still dropped", "fan",
                                                 time.time())) is False)

        kind_notifier.set_min_interval_s(7.5)
        check("set_min_interval_s applies a new window at runtime",
              kind_notifier.min_interval_s == 7.5)

    # --- alert criteria are runtime-changeable -------------------------------
    with FakeDiscord() as crit_disc:
        crit_state = AlertState()
        crit_notifier = WebhookNotifier(crit_disc.url, min_interval_s=10,
                                        retries=0, kinds={"motion"})
        crit_state.set_motion_rearm_s(0.05)
        crit_notifier.set_min_interval_s(0)
        first = [crit_notifier.emit(ev)
                 for ev in crit_state.update({"pir": 1})]
        got = wait_until(lambda: len(crit_disc.posts) == 1)
        crit_state.update({"pir": 0})
        time.sleep(0.4)  # > the 0.05 s re-arm; next 0-frame must close the episode
        crit_state.update({"pir": 0})  # quiet long enough: motion re-arms here
        second = [crit_notifier.emit(ev)
                  for ev in crit_state.update({"pir": 1})]
        got2 = wait_until(lambda: len(crit_disc.posts) == 2)
        crit_notifier.close()
        check("lowered re-arm window re-announces motion immediately",
              all(first) and got and all(second) and got2,
              f"posts={crit_disc.posts}")

    # --- the URL stays out of the logs --------------------------------------
    joined = "\n".join(log_text)
    check("webhook URL never appears in a log line",
          "discord.com/api/webhooks" not in joined
          and "/webhook" not in joined
          and "127.0.0.1" not in joined,
          f"{len(log_text)} log lines checked")

    # --- board1 down is announced once, not twice ---------------------------
    unit = AlertState()
    unit.update({"board1Online": True})
    down = unit.on_disconnect("board1")
    repeated = unit.update({"board1Online": False})
    check("board1 socket close is not repeated by board2 telemetry",
          len(down) == 1 and repeated == [],
          f"{[e.text for e in down]}, {[e.text for e in repeated]}")

    notify_log.removeHandler(handler)
    print(f"\n{checks - len(failures)}/{checks} checks passed")
    if failures:
        print("failed: " + ", ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
