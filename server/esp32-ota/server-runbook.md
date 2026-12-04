# Runbook — esp32-ota

Firmware distribution host for the ESP32 environmental-monitoring boards: one
stdlib-Python container serving a version manifest and `.bin` images on
`127.0.0.1:8088`, reached by the boards over the Cloudflare tunnel (or on the
LAN for bench work). GET-only — nothing can be pushed through it.

## Health

```sh
curl -s http://127.0.0.1:8088/health           # {"status":"ok"}
curl -s 'http://127.0.0.1:8088/version?board=board2'
cd /srv/apps/esp32-ota && docker compose ps
```

## Publish / roll back

Publishing and rolling back are the same command with a different version
number — the manifest is the only state, and the AI/board side compares
versions by plain inequality, so a lower number is a valid downgrade.

```sh
cd /srv/apps/esp32-ota
./release.sh board2 2.1.0      # publish
./release.sh board2 2.0.0      # roll back (the .bin must still be in firmware/)
```

The server re-reads `manifest.json` per request, so the change is live the
moment the script prints — no container restart, no downtime. `release.sh`
warns when the target `.bin` is not staged yet (the board would 404 and keep
running its current firmware).

Staging an image changes nothing until the manifest points at it:

```sh
scp /tmp/fw/board2.ino.bin siravid.cloudflare:/srv/apps/esp32-ota/firmware/board2-2.1.0.bin
```

## Endpoints

| Request | Response |
|---|---|
| `GET /version?board=board2` | `{"board": "board2", "version": "2.1.0"}`; 404 for an unknown board |
| `GET /firmware/board2.bin` | image for that board's current manifest version |
| `GET /firmware/board2-2.0.0.bin` | that exact staged image (pinned pull) |
| `GET /health` | `{"status": "ok"}` |
| any `POST`/`PUT`/`DELETE`/`PATCH`/`HEAD` | 501 `{"error": "GET only"}` |

The manifest key (`board1`/`board2`) is the wrong-firmware guard: a request
name is only served if it starts with a board id that exists in the manifest,
so a Board 1 image can never be handed to Board 2.

## Common failures

| Symptom | Cause | Fix |
|---|---|---|
| `/version` 404 for a board that is in `manifest.json` | manifest unreadable/invalid JSON in the container | `docker compose exec ota cat /data/manifest.json`; check the bind mount |
| 404 on `/firmware/<board>.bin` | `<board>-<version>.bin` for the manifest version is not staged | stage it, or point the manifest at a staged version |
| boards never see a new version | boards poll on their own interval (10 min; 60 s in demo builds) and check on first loop | press EN/reset on the board to force an immediate check |
| container restarting | manifest volume missing or image broken | `docker compose logs ota` |

## Public exposure

Loopback only. The tunnel hostname `env-ota.siravidthongsook.net` →
`http://127.0.0.1:8088` is a dashboard action (see `expose-service.md`); it is
not configured yet, so the boards currently reach the host on the LAN or not at
all. Once the route exists, `exposure: public-tunnel` + `domain` in
`inventory/services.yaml` are already set.

No Access policy: the service is anonymous-readable but read-only, and firmware
images are not secret. Add Cloudflare Access (or a token header) only if that
changes.
