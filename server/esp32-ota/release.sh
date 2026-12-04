#!/bin/sh
# usage: ./release.sh board2 2.1.0     — set = publish, old number = rollback
# Rollback is the same command with the previous version number; the board
# downgrades because the firmware compares versions by plain inequality.
set -eu

if [ "$#" -ne 2 ]; then
    echo "usage: $0 <board1|board2> <version>" >&2
    exit 2
fi

# Manifest lives next to this script (host path), not the container's
# /data/manifest.json - the container sees the same file read-only.
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

python3 - "$DIR/manifest.json" "$1" "$2" <<'EOF'
import json, pathlib, sys

path, board, version = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
m = json.loads(path.read_text())
if board not in m:
    sys.exit(f"error: unknown board {board!r}; manifest has {sorted(m)}")
m[board] = version
path.write_text(json.dumps(m))
print("manifest:", m)

image = path.parent / "firmware" / f"{board}-{version}.bin"
if not image.is_file():
    print(f"warning: {image.name} is not staged yet - the board will get a 404 "
          f"and keep running its current firmware", file=sys.stderr)
EOF
