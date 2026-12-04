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
| `app/main.py` | the whole relay (aiohttp): viewer, health, both board sockets |
| `app/viewer.html` | single-page ops dashboard; TURBO + firmware row are capability-flagged |
| `app/Dockerfile` | `python:3.12-alpine` + aiohttp, uid 1000, read-only-compatible |
| `compose.yaml` | loopback publish, healthcheck, log caps, env from `.env` |
| `.env` | `GW_TOKEN` (0600, never committed/copied into docs) |
| `.env.example` | shape of `.env` |
| `tools/selftest.py` | protocol test, spawns the app locally (21 checks) |
| `tools/smoke.py` | same contract against an already-running gateway (local or tunnel) |
| `tools/fake_board2.py` | bench board: hello + 1 s telemetry, applies fan cmds, acks |
| `tools/viewer_dom_test.js` | jsdom check of the viewer's render + feature detection |

## Run locally

```sh
cd remote-system/build/esp32-gw
python3 -m venv .venv && .venv/bin/pip install 'aiohttp>=3.10,<4'   # once
cp .env.example .env && chmod 600 .env && $EDITOR .env               # set GW_TOKEN
.venv/bin/python app/main.py        # reads GW_TOKEN from ../.env (next to compose.yaml)
# → http://127.0.0.1:8091/
```

Defaults: `GW_BIND=0.0.0.0` (container-internal), `GW_PORT=8091`. Set
`GW_BIND=127.0.0.1` for a bench run you do not want on the LAN.

## Test

```sh
.venv/bin/python tools/selftest.py          # starts/stops its own instance, port 18091
GW_TOKEN=… .venv/bin/python tools/smoke.py  # against a running instance/tunnel
```

`tools/viewer_dom_test.js` needs `jsdom` once (`npm i jsdom@25` in a scratch
dir), then `node tools/viewer_dom_test.js`; it drives the page with a fake
WebSocket and checks firmware row, TURBO show/hide across `caps`, offline
banner, AI badge, and the exact cmds each button sends.

Bench loop with a fake board (no hardware):

```sh
.venv/bin/python tools/fake_board2.py --url ws://127.0.0.1:8091/ws/board2
.venv/bin/python tools/fake_board2.py --url ws://127.0.0.1:8091/ws/board2 \
    --fw 2.1.0 --caps turbo        # shows the TURBO button in the viewer
```

## Deploy (home server)

```sh
rsync -az --delete --exclude '.venv' --exclude '.env' --exclude '__pycache__' \
  ./ siravid.cloudflare:/srv/apps/esp32-gw/
scp .env siravid.cloudflare:/srv/apps/esp32-gw/.env
ssh siravid.cloudflare 'chmod 600 /srv/apps/esp32-gw/.env && \
  cd /srv/apps/esp32-gw && docker compose up -d --build'
curl -sS http://127.0.0.1:8091/health   # on the server
```

`GW_TOKEN` rotation: edit `/srv/apps/esp32-gw/.env`, then
`docker compose up -d` (restart re-reads it). Update the phone/cheat-sheet copy.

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
board → gw   {"type":"ack","op":"fan","ok":true}
board → gw   {"type":"ack","op":"fan","ok":false,"error":"bad fan cmd"}
gw → viewer  {"type":"status","board1":bool,"board2":bool,"fw":"…"}
board1 → gw  {"type":"telemetry","temperature":…,"humidity":…,"pir":…,"lux":…}
gw → board2  {"type":"board1","src":"board1", …the same fields}
```

Rules the code enforces:

- Viewing is open; every `cmd` needs `token` == `GW_TOKEN` (`hmac.compare_digest`).
  Missing/wrong token: dropped with a log line, no reply, no forward.
- The token is stripped before a cmd reaches a board.
- Shape errors are exactly `bad fan cmd` (unknown op/mode, speed not int 0–100,
  no mode and no speed) and `bad b1 fields` (board1 telemetry missing any of
  temperature/humidity/pir/lux). The board can also answer `bad fan cmd` itself
  when a mode exists in the protocol but not in that firmware build (turbo/ai).
- Mode shape is `auto|manual|ai|turbo`, but the gateway does not judge
  capability — the board does, so a stale turbo cmd on 2.0.0 gets
  `ack ok:false "bad fan cmd"` from the board, never a silent success.
- One socket per board id; a second connection replaces the first.
- A viewer on connect gets the current status plus the last telemetry snapshot.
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
