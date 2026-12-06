# esp32-gw — remote gateway for the ESP32 env monitor

Implementation of `remote-system/02-remote-gateway.md`. This directory is the
source of truth; the deployed copy is `/srv/apps/esp32-gw` on `siravid.cloudflare`
(rsync this tree there, never edit on the server).

```text
board2 (site Wi-Fi) ──wss──┐
board1 (site Wi-Fi) ──wss──┤   Cloudflare Tunnel    ┌─ /ws/board2  hub: telemetry ↑, cmds ↓
                           ├── env-gw… ──► 127.0.0.1:8091
browser (anywhere) ──wss───┘                       ├─ /ws/board1  relay → board2
                                                   ├─ /ws/viewer  telemetry ↓, cmds ↑
                                                   └─ /            viewer page
```

Everything is outbound. The gateway is reachable only through the tunnel; the
container publishes `127.0.0.1:8091` on the host. `8091`, not the plan's `8090`:
`8090` is already taken on this host by `siravidfish`.

## Files

| Path | Purpose |
|---|---|
| `app/main.py` | the whole relay (aiohttp): viewer, login/session, health, both board sockets, webhook settings endpoints |
| `app/auth.py` | scrypt password check, signed `gw_sess` cookie, per-IP login throttle. Stdlib only |
| `app/hash_password.py` | prompts twice, prints a `GW_AUTH_PASSWORD_HASH` value. Stdlib only |
| `app/notify.py` | Discord alerts: `AlertState` (transition detection) + `WebhookNotifier` (queue, dedupe, retry, runtime `set_url`, `send_test`). Stdlib only |
| `app/viewer.html` | single-page ops dashboard; the signed-in session is the only credential (no token box — TURBO is capability-flagged; charts keep a hoverable 30 min history (1m/5m/30m window) |
| `app/settings.html` | dedicated Discord webhook settings page served at `/settings` (same shell + session rule; no WebSocket needed) |
| `app/login.html` | the sign-in form served by `GET /login` |
| `app/Dockerfile` | `python:3.12-alpine` + aiohttp, uid 1000, read-only-compatible |
| `compose.yaml` | loopback publish, healthcheck, log caps, env from `.env` |
| `.env` | `GW_TOKEN` (+ `GW_AUTH_EMAIL`/`GW_AUTH_PASSWORD_HASH`/`GW_SESSION_SECRET` when login is on), 0600, never committed |
| `.env.example` | shape of `.env` |
| `tools/selftest.py` | protocol test, spawns two local instances — legacy + auth (52 checks) |
| `tools/test_notify.py` | offline Discord test: fake endpoint, no aiohttp, no boards |
| `tools/smoke.py` | same contract against an already-running gateway (local or tunnel) |
| `tools/fake_board2.py` | bench board: hello + 1 s telemetry, applies fan cmds, acks |
| `tools/viewer_dom_test.js` | jsdom check of the viewer's render + feature detection, plus the /settings page's webhook card |
| `settings.json` | runtime settings written by the page (git-ignored, 0600; `state/settings.json` in the container) |

## Run locally

```sh
cd server/esp32-gw
python3 -m venv .venv && .venv/bin/pip install 'aiohttp>=3.10,<4'   # once
cp .env.example .env && chmod 600 .env && $EDITOR .env               # set GW_TOKEN
.venv/bin/python app/main.py        # reads GW_TOKEN from ../.env (next to compose.yaml)
# → http://127.0.0.1:8091/
```

Add the login trio from [Viewer login](#viewer-login-optional-recommended) to
`.env` to require sign-in; leave it out to keep the legacy open viewer.

Defaults: `GW_BIND=0.0.0.0` (container-internal), `GW_PORT=8091`. Set
`GW_BIND=127.0.0.1` for a bench run you do not want on the LAN.

## Test

```sh
.venv/bin/python tools/selftest.py          # starts/stops two instances (legacy + auth)
GW_TOKEN=… .venv/bin/python tools/smoke.py  # against a running instance/tunnel
```

`tools/selftest.py` starts both modes on 127.0.0.1:18091 (legacy, `auth:false`)
and 127.0.0.1:18092 (login enforced), so the open-viewer contract and the login
contract are proved in the same run. `tools/smoke.py` upgrades its viewer
socket with `X-GW-Token` and accepts either the page or the `/login` redirect,
so it works against both modes.

`tools/viewer_dom_test.js` needs `jsdom` once (`npm i jsdom@25` in a scratch
dir), then `node tools/viewer_dom_test.js`; it drives the page with a fake
WebSocket and a fake `/health`, and checks the two firmware badges (live,
offline, board1 without `fw`), TURBO show/hide across `caps`, offline banner,
AI badge, the exact cmds each button sends, the legacy token row vs the login
mode (no token in cmds, Log out shown), and the 4001 session-expiry redirect.

Bench loop with a fake board (no hardware):

```sh
.venv/bin/python tools/fake_board2.py --url ws://127.0.0.1:8091/ws/board2
.venv/bin/python tools/fake_board2.py --url ws://127.0.0.1:8091/ws/board2 \
    --fw 2.1.0 --caps turbo        # shows the TURBO button in the viewer
```

## Viewer login (optional, recommended)

The gateway sits behind a public tunnel, so set a login unless the legacy open
viewer is genuinely wanted. Three vars in `.env` next to `compose.yaml`:

```sh
GW_AUTH_EMAIL=you@example.com
GW_AUTH_PASSWORD_HASH='scrypt$16384$8$1$…'   # python3 app/hash_password.py
GW_SESSION_SECRET=…                          # openssl rand -hex 32
```

`python3 app/hash_password.py` prompts twice with `getpass` and prints the hash
(stdlib only, N=16384 r=8 p=1). Keep it **single-quoted** in `.env`: it
contains `$`, which docker compose would otherwise read as a variable. The
session secret is independent of `GW_TOKEN`.

With `GW_AUTH_PASSWORD_HASH` set the boot is fail-closed — a missing email or
session secret, or a malformed hash, refuses to start — and:

| Request | Result |
|---|---|
| `GET /` | 302 → `/login` unless `gw_sess` is valid |
| `GET /login` | the form (redirects to `/` when already signed in) |
| `POST /login` | 303 → `/` + cookie on success; 401 "wrong email or password"; 429 when throttled |
| `POST /logout` | clears the cookie (`Max-Age=0`), 303 → `/login` |
| `WS /ws/viewer` | 401 **before** the upgrade without a session cookie or `X-GW-Token` |
| `GET /health` | open, now carries `"auth": true/false` |
| `WS /ws/board{1,2}` | unchanged, open (see the follow-up below) |

Session model: one stateless cookie, no server store.
`gw_sess = b64url({"v":1,"exp":…}) + "." + b64url(HMAC-SHA256(GW_SESSION_SECRET, payload))`,
30 days, `HttpOnly; SameSite=Lax; Path=/`, and `Secure` only when the request
came through the tunnel (`CF-Connecting-IP` present) so a bench login on
`http://127.0.0.1` still works. Expiry is checked twice: on every request and,
for a live socket, by closing it with code `4001` — the page then goes to
`/login`.

Hardening: each failed attempt waits 0.5 s and counts against the client IP
(`CF-Connecting-IP` when present, else the socket peer); 10 failures in 15 min
→ 429 for the rest of that window. The message never says which half was
wrong, and only `failed login from <ip>` is logged. `POST /login` and
`POST /logout` reject a cross-origin `Origin` with 403, and behind the tunnel
they require the header to be present at all; `SameSite=Lax` is the second
line of defence.

CLI and tools: `tools/smoke.py` and anything else scripted upgrades
`WS /ws/viewer` with `X-GW-Token: $GW_TOKEN` instead of a cookie. A per-cmd
`token` field is still accepted on a socket that has no session — that is the
whole legacy path — and either credential is stripped before a cmd reaches the
board.

Rotation:

| Want | Do |
|---|---|
| Log every session out | change `GW_SESSION_SECRET`, restart (`docker compose up -d`) |
| Change the password | rerun `app/hash_password.py`, update `GW_AUTH_PASSWORD_HASH`, restart |
| Turn login off again | unset `GW_AUTH_PASSWORD_HASH` (legacy mode) |

Legacy mode is today's behaviour exactly: with the hash unset the log says
`AUTH DISABLED — legacy open-viewer mode`, `/` is served to anyone, no
redirect and no 401, and commands need the per-cmd `GW_TOKEN`. The viewer
page carries no token UI in either mode — its commands ride the login
session, so against a legacy gateway they are dropped (the page says so in
its Activity log); the per-cmd token remains a CLI/non-browser credential.

Known follow-up, out of scope here: `WS /ws/board{1,2}` still accept any
connection that can reach the tunnel, so the tunnel URL alone is enough to
inject telemetry. Locking the boards down needs a firmware-side credential.

## Notifications (Discord)

The gateway owns alerting; firmware is unchanged. Alerts read Board 2's
telemetry, so nothing changes on the boards.

### Webhook settings on the dedicated /settings page

The sidebar's **Discord webhook** entry opens a dedicated page (`/settings`,
same session rule as the dashboard) — no shell, no restart:

| Control | What it does |
|---|---|
| URL field | paste the channel webhook URL; **Show** unhides it while typing |
| **Save** | validates the URL shape, applies it immediately, persists it |
| **Send test** | one synchronous probe POST; the card shows delivered / failed |
| **Clear** | deletes the stored URL; alerts stop until a new one is set |

The status line shows `configured · ends <last 4 chars of the token>` — the
URL itself is never sent back to the browser or logged.

HTTP surface (session required for both POSTs, `Origin` checked like login):

| Request | Result |
|---|---|
| `GET /settings` | the settings page — `302 → /login` without a session when login is on |
| `GET /settings/notify` | `{"configured": bool, "hint": "…abcd"}` — open read when login is off |
| `POST /settings/notify` | `{"url": "https://discord.com/api/webhooks/<id>/<token>"}` set/replace; `{"url": ""}` clears; anything not matching that shape is a 400 |
| `POST /settings/notify/test` | one probe POST, bypassing queue/dedupe/rate limit; `{"ok": true/false, "detail": …}` |

Persistence: the URL is written to the JSON **settings file**
(`GW_SETTINGS_FILE`, default `settings.json` next to `compose.yaml`; the
container mounts `./state` and uses `/data/settings.json`), atomically with
`0600`. That file's value wins over `GW_DISCORD_WEBHOOK` from `.env` at every
restart, so what the page saved is what boots. The env var stays the
bootstrap default for an install that never opened the card.

Legacy mode (login disabled) has no browser credential, so both POSTs answer
`403` there and the card is read-only — the same rule as legacy cmds being
dropped. URL shape is validated before anything is saved or POSTed.

The URL is a bearer secret: anyone holding it can post to that channel. It
lives only in the settings file / `.env` (0600, git-ignored); `.env.example`
shows a commented placeholder. It is never written to a log line — `notify.py`
logs only the event kind and an HTTP status code.

What triggers a message (all read from Board 2's telemetry, so nothing changes
on the boards):

| Trigger | Message |
|---|---|
| `pir` goes 0 → 1 (one post per motion episode; the episode re-arms only after the PIR has been quiet for 30 s) | `Motion detected (Board 1 PIR)` |
| `fanMode` changes | `Fan mode: manual` |
| `fanPercent` crosses 0 (up or down) | `Fan on (65%)` / `Fan off` |
| `aiDecision` changes | `AI decision: on` |
| Board 1 goes from online to offline, or its socket closes | `Board 1 offline` / `board1 disconnected` |
| A board's `hello` reports a new `fw` (never the first hello after boot) | `board2 firmware now 2.1.0` |
| A board socket closes | `board2 disconnected` |

The first telemetry frame only sets a baseline, so restarting the gateway does
not re-announce the current fan mode. Each kind has a 10 s minimum interval
(`DEFAULT_MIN_INTERVAL_S`), so a flapping sensor cannot spam the channel. A 5xx
or 429 response is retried twice with backoff; a 4xx is logged and dropped.
The POST always carries an `esp32-gw-notify` User-Agent: Discord's Cloudflare
rejects the default `Python-urllib` signature with HTTP 403 (error 1010).

Test it with no boards, no aiohttp and no tunnel — a fake Discord endpoint is
started on an ephemeral local port:

```sh
python3 tools/test_notify.py
```

Deploy note: `compose.yaml` already forwards `GW_DISCORD_WEBHOOK` (and the
three `GW_AUTH_*` vars) into the container, mounts `./state` for the runtime
settings file, and `app/Dockerfile` copies `notify.py` and `auth.py`.

## Deploy (home server)

```sh
rsync -az --delete --exclude '.venv' --exclude '.env' --exclude '__pycache__' \
  --exclude 'state' \
  ./ siravid.cloudflare:/srv/apps/esp32-gw/
ssh siravid.cloudflare 'mkdir -p /srv/apps/esp32-gw/state && chown 1000:1000 /srv/apps/esp32-gw/state'
scp .env siravid.cloudflare:/srv/apps/esp32-gw/.env
ssh siravid.cloudflare 'chmod 600 /srv/apps/esp32-gw/.env && \
  cd /srv/apps/esp32-gw && docker compose up -d --build'
curl -sS http://127.0.0.1:8091/health   # on the server
```

`state/` must exist and be writable by uid 1000 (the container user) before
the first boot with the webhook card — the container writes
`state/settings.json` there; `rsync --exclude 'state'` keeps the server's copy
from being deleted on redeploy.

`GW_TOKEN` rotation: edit `/srv/apps/esp32-gw/.env`, then
`docker compose up -d` (restart re-reads it). Update the phone/cheat-sheet copy.
The `GW_AUTH_*` trio lives in the same `.env`; after editing it a
`docker compose up -d` is enough (only app code changes need `--build`).

## Tunnel ingress — dashboard-side, not on the host

The tunnel runs from a token (`cloudflared tunnel run --token …`), so its
config is remote-managed: there is no `/etc/cloudflared/config.yml` to edit and
no `cert.pem` for `cloudflared tunnel route`. Add the route in the Cloudflare
Zero Trust dashboard:

1. Networks → Tunnels → the existing tunnel (`fb969a73-dba1-40d7-84ad-3bca9b12f51c`).
2. Public Hostname → Add a public hostname.
   - Subdomain `env-gw`, Domain `siravidthongsook.net`
   - Service type `HTTP`, URL `127.0.0.1:8091`
3. Save, wait for the DNS record (`env-gw` CNAME → `…cfargotunnel.com`), then:

```sh
curl -sS https://env-gw.siravidthongsook.net/health
GW_TOKEN=… python3 tools/smoke.py --url wss://env-gw.siravidthongsook.net
```

Until that route exists, `env-gw.siravidthongsook.net` does not resolve and the
gateway is loopback-only — the correct fail-closed state.

## Protocol

```text
board → gw   {"type":"hello","board":"board2","fw":"2.0.0"}
board → gw   {"type":"telemetry", …same fields as /api/data, plus fw (+caps)}
gw → board   {"type":"cmd","op":"fan","mode":"auto"|"manual"}   / {"…","speed":0-100}
gw → board   {"type":"cmd","op":"ota"}          (viewer "Check for update"; no payload)
board → gw   {"type":"ack","op":"fan","ok":true}
board → gw   {"type":"ack","op":"fan","ok":false,"error":"bad fan cmd"}
board → gw   {"type":"ack","op":"ota","ok":true}
gw → viewer  {"type":"status","board1":bool,"board2":bool,"fw":"…","fw1":"…"}
gw → viewer  {"type":"history","samples":[[ts_ms, telemetry-payload], …]}   (on viewer connect, when any retained)
board1 → gw  {"type":"telemetry","temperature":…,"humidity":…,"pir":…,"lux":…}
gw → board2  {"type":"board1","src":"board1", …the same fields}
```

Rules the code enforces:

- With login enabled, `/` and `/ws/viewer` need a `gw_sess` session (or the
  `X-GW-Token` header on the upgrade for CLI tools). With it unset, viewing is
  open — see [Viewer login](#viewer-login-optional-recommended).
- On a viewer socket that has **no** session (legacy mode, or a CLI tool that
  sent neither credential), every `cmd` needs `token` == `GW_TOKEN`
  (`hmac.compare_digest`). Missing/wrong token: dropped with a log line, no
  reply, no forward.
- The token is stripped before a cmd reaches a board.
- Shape errors are exactly `bad fan cmd` (unknown mode, speed not int 0–100,
  no mode and no speed), `bad cmd` (op that is neither `fan` nor `ota`) and
  `bad b1 fields` (board1 telemetry missing any of
  temperature/humidity/pir/lux). The board can also answer `bad fan cmd` itself
  when a mode exists in the protocol but not in that firmware build (turbo/ai).
- Mode shape is `auto|manual|ai|turbo`, but the gateway does not judge
  capability — the board does, so a stale turbo cmd on 2.0.0 gets
  `ack ok:false "bad fan cmd"` from the board, never a silent success.
- `{"op":"ota"}` carries no payload: the gateway only relays it, the board
  decides whether a check may run and acks `ok:true` as soon as it has queued
  one. A build older than 2026-12-04 ignores the op and sends no ack at all,
  which the viewer surfaces as "no ack after 4 s".
- The `arduino` WebSocket subprotocol is accepted, so aiohttp stops logging
  "protocols don't overlap" on every board connect.
- One socket per board id; a second connection replaces the first.
- A viewer on connect gets the current status plus the last telemetry snapshot.
- Between status and snapshot, a connecting viewer also gets one `history`
  frame with the retained Board 2 telemetry (`[epoch_ms, payload]` pairs,
  last 1800 samples ≈ 30 min at the board's 1 s cadence, memory only — a
  gateway restart starts empty). The viewer seeds its charts from it, so a
  reload or a second browser still shows the last 30 min; reconnect overlap
  is deduped by timestamp. Samples are absolute epoch ms from the gateway
  clock; the viewer corrects only future skew (a gateway clock ahead of the
  browser) and never shifts a stale block toward "now" — a board outage
  leaves an honest gap instead of repainting old data as recent history.
  The History window (1m/5m/30m, default 5m) picks
  how much of the retained span the sparklines and health bars display:
  hovering (or arrow-keying) a sparkline reads back the exact time + value
  of the nearest retained sample, and each health-bar bucket's tooltip
  carries its span and ok/warn/bad counts.
- `status.fw` is Board 2's last `hello` fw and `status.fw1` is Board 1's. The
  gateway keeps them as a last-seen cache; the viewer renders one only while
  that board's flag is true, so an offline board shows `—`, never a stale fw.
- "Board offline" is the viewer's 15 s no-telemetry rule, plus an immediate
  status frame when the board socket closes.

## Firmware side

`Board2/board2/board2.ino` got one new FreeRTOS task:

- `4B. REMOTE GATEWAY` config block (`GW_MODE`, `GW_HOST/PORT/PATH`,
  `GW_SEND_INTERVAL_MS`, `FIRMWARE_VERSION`, optional `GW_CAPS`).
- `buildTelemetry(JsonDocument&)` — the old `handleDashboardData` body, now
  shared by `/api/data` and the WS sender; it also sets `fw` (and `caps` when
  `GW_CAPS` is defined).
- `13B. REMOTE GATEWAY WS TASK` — `beginSSL` out to the tunnel, hello, 1 s
  telemetry, `gwApplyFanCmd()` edits `fanState` under `fanMutex` (the fan task
  remains the only PWM writer), ack back. `GW_MODE 0` compiles it out.
- Task registered in `setup()` with an 8 KB stack (TLS handshake runs there).

Library: **links2004/arduinoWebSockets** (Arduino Library Manager, tested with
2.7.3) + ArduinoJson 7. `GW_HOST` can be overridden from `WiFiSecrets.h`.
Compile-checked with PlatformIO (`esp32dev`, arduino core 3.x, `-Wall`, 0
warnings); not flashed — flashing is the user's step.

## Deviations from the plan doc (interpretations)

1. **Port 8091** instead of 8090: 8090 is already `siravidfish` on this host.
2. **No `setInsecure()` call**: `WebSocketsClient` 2.7.3 has no such method;
   `beginSSL(host, port, path)` without a fingerprint already calls
   `WiFiClientSecure::setInsecure()` on ESP32.
3. **8 KB wsTask stack** (plan says 4 KB): the mbedTLS handshake runs inside
   that task; 4 KB is not safe there.
4. **Ingress not edited on the host**: remote-managed tunnel, see above.
5. **Board1 payload validation** added even though the plan says "does not look
   inside it": required to produce the `bad b1 fields` error string. Valid
   payloads are relayed unchanged (plus `type`/`src`).
6. **Gateway-side cmd validation**: required for `bad fan cmd` when the cmd
   never reaches a board; valid cmds are forwarded verbatim minus `token`.
7. **`ai` accepted as a mode shape** now, so task 01's AI button works without
   another gateway change; 2.0.0 rejects it with `bad fan cmd` until then.
8. **`GW_CAPS` hook**: the viewer's TURBO button is already implemented and
   tested (`caps === "turbo"`); task 08 only has to add `FAN_MODE_TURBO` and
   `#define GW_CAPS "turbo"`.
