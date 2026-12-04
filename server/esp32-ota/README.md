# esp32-ota — local source for task 04

Firmware distribution host for Board 1 / Board 2 (`../04-ota-host-server.md`,
design rationale in `../ota-design-reference.md` §8). Deployed to
`/srv/apps/esp32-ota` on `siravid.cloudflare`; runbook lives on the server at
`/srv/home-infra/docs/runbooks/esp32-ota.md` (copy: `server-runbook.md` here).

```text
esp32-ota/
├── compose.yaml        # bind 127.0.0.1:8088, ro mounts, 64 MB cap
├── manifest.json       # {"board1": "1.0.0", "board2": "2.0.0"} - the only state
├── release.sh          # ./release.sh board2 2.1.0 | board2 2.0.0 (rollback)
├── firmware/README.md  # what to stage before demo day (no .bin is committed)
├── server-runbook.md   # health, publish/rollback, endpoints, failures
└── app/
    ├── update_server.py  # stdlib HTTP, GET-only, ~90 lines
    └── Dockerfile        # python:3.12-alpine, uid 1000
```

## Deploy

```sh
rsync -av ./ siravid.cloudflare:/srv/apps/esp32-ota/
ssh siravid.cloudflare 'cd /srv/apps/esp32-ota && docker compose up -d --build'
```

## Run locally

`OTA_ROOT` points the server at a copy of this tree (in the container the data
root is `/data`, from the compose mounts):

```sh
OTA_ROOT=$PWD python3 app/update_server.py    # 127.0.0.1:8088
curl -s 'http://127.0.0.1:8088/version?board=board2'
```

## How it differs from the plan text, and why

| Plan says | Built as | Why |
|---|---|---|
| bind `127.0.0.1:8080` | `8088` | `0.0.0.0:8080` is already `mcvtools` on this host |
| manifest loaded once at startup | re-read per request | `release.sh` publishes by editing the file; otherwise every release needs a container restart, and the demo's "one command" would be two |
| `GET /firmware/<id>.bin` | `<board>.bin` **or** `<board>-<version>.bin` | H3 pulls a pinned name; both forms now work, and a request is only served if its prefix is a manifest board key (the wrong-firmware guard) |
| `ROOT = /data` | `OTA_ROOT` env, default `/data` | the script sits in `/app`, so a path guessed from `__file__` resolves to `/` — that bug only showed up in the container |
| — | `GET /health` | container healthcheck + inventory health probe |
| — | `POST/PUT/DELETE/PATCH/HEAD` → 501 JSON | the plan only names POST; every non-GET is refused explicitly |

`release.sh` resolves the manifest next to itself (`$DIR/manifest.json`) rather
than the container's `/data/manifest.json`, because it runs on the host against
the same file the container mounts read-only. It also warns when the target
`.bin` is not staged.

## Verification (2026-12-04)

Local (`OTA_ROOT`, placeholder bins) and on the deployed container, all passed:

| Test | Result |
|---|---|
| H1-local `/version?board=board2` | 200 `{"board": "board2", "version": "2.0.0"}` |
| H2 `/version?board=board99` | 404 |
| H3 `/firmware/board2-2.0.0.bin`, `/firmware/board2.bin` | 200, bytes `cmp`-identical to the staged file |
| H4 (proxy) host-side SIGKILL of the container pid | restarted by policy, `restarts=1`, endpoint back within ~2 s |
| H5 `POST /version` | 501 `{"error": "GET only"}` |
| H6 `./release.sh board2 2.1.0` → `2.0.0` | version and served image flip both ways, no restart |
| wrong-firmware guard | `board2-1.0.0.bin` (a Board 1 version) 404s; `board1.bin` only serves the Board 1 image |
| traversal `GET /firmware/..%2fmanifest.json` | 404 |

Pending: H1/real H3 over `https://env-ota.siravidthongsook.net` (tunnel ingress
not added — dashboard action, DNS is still NXDOMAIN), and a true cold-boot H4
(needs a host reboot; the crash-restart above is the proxy used instead).
