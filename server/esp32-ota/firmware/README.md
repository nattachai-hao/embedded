# firmware/ — staged images

The server serves `<board>-<version>.bin` from this directory, choosing the
version from `../manifest.json`. No image is committed here: `.bin` files come
from `arduino-cli compile` and are git-ignored along with the rest of
`remote-system/`.

## What must be staged before demo day

Per `../../08-ota-demo.md` (update + rollback beats), both Board 2 images:

| File | Role |
|---|---|
| `board2-2.1.0.bin` | update target — adds fan TURBO mode, `caps: "turbo"`, `fw: "2.1.0"` |
| `board2-2.0.0.bin` | rollback target — current firmware, no TURBO |

Board 1 (`board1-1.0.0.bin`, etc.) only becomes relevant at task 06.

## Staging a build

```sh
arduino-cli compile --fqbn esp32:esp32:esp32 --output-dir /tmp/fw Board2/board2
scp /tmp/fw/board2.ino.bin siravid.cloudflare:/srv/apps/esp32-ota/firmware/board2-2.1.0.bin
# then publish it (edits the manifest):
ssh siravid.cloudflare 'cd /srv/apps/esp32-ota && ./release.sh board2 2.1.0'
```

Staging a `.bin` alone changes nothing — only the manifest decides what the
boards are offered. That is also why a rollback needs no re-upload.
