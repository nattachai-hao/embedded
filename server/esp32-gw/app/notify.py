"""Discord notifications for esp32-gw.

One public surface: AlertState (pure event detection) + WebhookNotifier (I/O).
Stdlib only: no aiohttp dependency, no hardware, no tunnel needed to test.
The webhook URL is a secret; it is never logged and lives in .env, not git.

Design: the gateway owns notifications, boards stay unchanged. AlertState reads
the same board2 telemetry the viewers get, so adding an alert never requires a
firmware change.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

log = logging.getLogger("esp32-gw.notify")

# One alert per kind per window; stops a flapping sensor from spamming Discord.
DEFAULT_MIN_INTERVAL_S = 10.0
# PIR quiet time that ends a motion episode: brief 0-blips between pir=1
# frames are the same person still walking, not new motion (screenshot
# showed ~20 "Motion detected" posts for one walk-past).
MOTION_REARM_S = 30.0

# The alert kinds the settings page offers. "board1"/"board" both mean "a
# board went offline" (one comes from telemetry, one from the disconnect
# path), so they collapse to one switchable kind: "board".
ALERT_KINDS = ("motion", "fan", "ai", "board", "ota")
KIND_LABELS = {
    "motion": "Motion starts (Board 1 PIR)",
    "fan": "Fan on / off, or mode change",
    "ai": "AI decision change",
    "board": "Board 1 or Board 2 goes offline",
    "ota": "New firmware after an OTA update",
}
# Bounds the settings page enforces; a saved file with junk must fail there,
# not silently change behaviour.
MIN_INTERVAL_RANGE_S = (1.0, 600.0)
MOTION_REARM_RANGE_S = (1.0, 600.0)


def canonical_kind(kind: str) -> str:
    return "board" if kind in ("board1", "board") else kind


@dataclass(frozen=True)
class NotifyEvent:
    kind: str
    text: str
    dedupe_key: str
    at: float


class AlertState:
    """Sole owner of last-seen telemetry values; detection does no I/O.

    The first payload only sets a baseline for levels: a gateway restart must
    not announce the fan mode the system already had. Motion is different:
    pir==1 is a momentary fact announced even on the first frame, but one
    episode announces once — a motion sensor emits brief 0-blips while the
    person is still moving, and without episode tracking every blip re-arms
    the 10 s dedupe and the channel fills with "Motion detected".
    """

    def __init__(self, motion_rearm_s: float = MOTION_REARM_S) -> None:
        self._prev: dict[str, object] = {}
        self._fw: dict[str, str] = {}
        self._motion_rearm_s = motion_rearm_s
        self._motion_open = False
        self._pir_quiet_since: float | None = None

    def set_motion_rearm_s(self, seconds: float) -> None:
        self._motion_rearm_s = seconds

    @property
    def motion_rearm_s(self) -> float:
        return self._motion_rearm_s

    def update(self, payload: dict) -> list[NotifyEvent]:
        events: list[NotifyEvent] = []
        now = time.time()

        # board1 fields (temperature/humidity/pir/lux) arrive inside board2's
        # telemetry; board1Online says whether those values are still fresh.
        board1_online = payload.get("board1Online")
        pir = payload.get("pir")
        if pir == 1 and board1_online is not False:
            self._pir_quiet_since = None  # sensor is not quiet while pir==1
            if not self._motion_open:
                self._motion_open = True
                events.append(NotifyEvent(
                    "motion", "Motion detected (Board 1 PIR)", "motion", now))
        elif pir == 0:
            if self._pir_quiet_since is not None and self._motion_open \
                    and now - self._pir_quiet_since >= self._motion_rearm_s:
                self._motion_open = False
                self._pir_quiet_since = None
            if self._pir_quiet_since is None:
                self._pir_quiet_since = now

        if board1_online is False and self._prev.get("board1Online") is True:
            events.append(NotifyEvent(
                "board1", "Board 1 offline", "board1-down", now))

        mode = payload.get("fanMode")
        prev_mode = self._prev.get("fanMode")
        prev_percent = self._prev.get("fanPercent")
        percent = payload.get("fanPercent")
        if isinstance(mode, str) and mode and prev_mode is not None and mode != prev_mode:
            events.append(NotifyEvent("fan", f"Fan mode: {mode}", "fan", now))
        elif isinstance(percent, int) and not isinstance(percent, bool) \
                and isinstance(prev_percent, int) and not isinstance(prev_percent, bool):
            # Mode is the primary signal; percent only covers on/off edges so a
            # ramping auto fan does not notify every step.
            if prev_percent == 0 and percent > 0:
                events.append(NotifyEvent("fan", f"Fan on ({percent}%)", "fan", now))
            elif prev_percent > 0 and percent == 0:
                events.append(NotifyEvent("fan", "Fan off", "fan", now))

        decision = payload.get("aiDecision")
        prev_decision = self._prev.get("aiDecision")
        if isinstance(decision, str) and decision \
                and prev_decision is not None and decision != prev_decision:
            events.append(NotifyEvent(
                "ai", f"AI decision: {decision}", "ai", now))

        self._prev.update({
            "pir": pir,
            "board1Online": board1_online,
            "fanMode": mode,
            "fanPercent": percent,
            "aiDecision": decision,
        })
        return events

    def on_hello(self, board_id: str, fw: str) -> list[NotifyEvent]:
        """First hello is boot status; a later one with a new fw is an OTA."""
        fw = str(fw or "").strip()
        old = self._fw.get(board_id)
        self._fw[board_id] = fw
        if not fw or not old or fw == old:
            return []
        return [NotifyEvent(
            "ota", f"{board_id} firmware now {fw}", f"fw:{board_id}", time.time())]

    def on_disconnect(self, board_id: str) -> list[NotifyEvent]:
        if board_id == "board1":
            # board2's next telemetry repeats the same fact as board1Online
            # false; keep both under one key so only one alert goes out.
            self._prev["board1Online"] = False
            key = "board1-down"
        else:
            key = f"disc:{board_id}"
        return [NotifyEvent(
            "board", f"{board_id} disconnected", key, time.time())]


class WebhookNotifier:
    """Holds the webhook policy: queue, dedupe, rate limit, retry, POST.

    An empty url makes every call a no-op, which is what keeps existing
    installs and the protocol selftest unchanged when no webhook is set.
    """

    def __init__(
        self,
        url: str,
        *,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        kinds: set[str] | None = None,
        retries: int = 2,
        timeout: float = 5.0,
        retry_backoff_s: float = 0.5,
    ) -> None:
        self.url = (url or "").strip()
        self._min_interval = min_interval_s
        self._kinds = set(kinds) if kinds is not None else set(ALERT_KINDS)
        self._retries = retries
        self._timeout = timeout
        self._retry_backoff = retry_backoff_s
        self._queue: queue.Queue[NotifyEvent] = queue.Queue()
        self._last_sent: dict[str, float] = {}
        self._closed = threading.Event()
        self._thread: threading.Thread | None = None
        if self.enabled:
            self._thread = threading.Thread(
                target=self._run, name="discord-notify", daemon=True)
            self._thread.start()
            log.info("discord webhook configured (url redacted)")
        else:
            log.info("discord webhook not configured; notifications are a no-op")

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    @property
    def kinds(self) -> set[str]:
        return set(self._kinds)

    @property
    def min_interval_s(self) -> float:
        return self._min_interval

    def set_kinds(self, kinds: set[str]) -> None:
        """Swap the posted alert kinds at runtime (the settings alerts endpoint)."""
        self._kinds = set(kinds) & set(ALERT_KINDS)

    def set_min_interval_s(self, seconds: float) -> None:
        self._min_interval = seconds

    def emit(self, ev: NotifyEvent) -> bool:
        if not self.enabled or self._closed.is_set():
            return False
        if canonical_kind(ev.kind) not in self._kinds:
            return False
        self._queue.put(ev)
        return True

    def close(self) -> None:
        """Drain what is queued, then stop the worker."""
        self._closed.set()
        if self._thread is not None:
            self._thread.join(timeout=self._timeout + 1)

    def set_url(self, url: str) -> None:
        """Swap the webhook at runtime (the viewer settings endpoint).

        Unlike close(), a swap does not re-send queued events to the new URL:
        close() first drains the queue to the *old* webhook (events already
        accepted belong to it), then the queue and rate-limit state reset for
        the new one. An empty url disables notifications again.
        """
        url = (url or "").strip()
        if url == self.url:
            return
        self._closed.set()
        if self._thread is not None:
            self._thread.join(timeout=self._timeout + 1)
        self.url = url
        self._queue = queue.Queue()
        self._last_sent = {}
        self._closed.clear()
        if self.enabled:
            self._thread = threading.Thread(
                target=self._run, name="discord-notify", daemon=True)
            self._thread.start()
            log.info("discord webhook updated (url redacted)")
        else:
            self._thread = None
            log.info("discord webhook cleared; notifications are a no-op")

    def send_test(self, text: str = "esp32-gw test notification") -> tuple[bool, str]:
        """One synchronous probe POST, bypassing queue, dedupe and rate limit."""
        if not self.enabled:
            return False, "no webhook configured"
        outcome = self._post(
            json.dumps({"content": text}).encode("utf-8"),
            NotifyEvent("test", text, "test", time.time()))
        if outcome == "ok":
            return True, "delivered"
        # _post already logged the HTTP status / error type; say it in words.
        return False, ("discord did not respond — check the gateway log"
                       if outcome == "retry" else
                       "discord rejected it — check the gateway log")

    def _run(self) -> None:
        while not self._closed.is_set() or not self._queue.empty():
            try:
                ev = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._send(ev)
            except Exception:  # a notification must never kill the worker
                log.exception("discord notify crashed, event dropped")
            finally:
                self._queue.task_done()

    def _send(self, ev: NotifyEvent) -> None:
        now = time.time()
        last = self._last_sent.get(ev.dedupe_key)
        if last is not None and now - last < self._min_interval:
            log.debug("discord notify suppressed by rate limit (%s)", ev.kind)
            return

        body = json.dumps({"content": ev.text}).encode("utf-8")
        for attempt in range(self._retries + 1):
            outcome = self._post(body, ev)
            if outcome == "ok":
                self._last_sent[ev.dedupe_key] = time.time()
                log.info("discord notify sent: %s", ev.text)
                return
            if outcome != "retry":
                return
            if attempt < self._retries and self._retry_backoff > 0:
                log.debug("discord notify retrying %s (%d/%d)",
                          ev.kind, attempt + 2, self._retries + 1)
                time.sleep(self._retry_backoff * (attempt + 1))
        log.warning("discord notify gave up (%s)", ev.kind)

    def _post(self, body: bytes, ev: NotifyEvent) -> str:
        """POST once. 'ok' | 'retry' | 'drop' — 4xx is not retried."""
        request = urllib.request.Request(
            self.url,
            data=body,
            # Discord's Cloudflare bans the default "Python-urllib" UA (error
            # 1010); any non-default UA passes, so identify the service.
            headers={"Content-Type": "application/json",
                     "User-Agent": "esp32-gw-notify/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                status = getattr(response, "status", 200) or 200
                if 200 <= status < 300:
                    return "ok"
                log.warning("discord notify HTTP %s (%s)", status, ev.kind)
                return "retry" if status >= 500 else "drop"
        except urllib.error.HTTPError as exc:
            # HTTPError carries the URL: log only the code, never str(exc).
            log.warning("discord notify HTTP %s (%s)", exc.code, ev.kind)
            return "retry" if exc.code >= 500 or exc.code == 429 else "drop"
        except (urllib.error.URLError, OSError) as exc:
            # Same rule: URLError can hold the URL, so only the type is logged.
            log.warning("discord notify transport error (%s): %s",
                        ev.kind, type(exc).__name__)
            return "retry"
