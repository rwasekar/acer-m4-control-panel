#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
OUT="$ROOT/dist"
STAGE="$(mktemp -d)"
mkdir -p "$OUT" "$STAGE/m4ctl/static"
cp "$ROOT/app.py" "$ROOT/device.py" "$STAGE/m4ctl/"
cp "$ROOT/static/index.html" "$STAGE/m4ctl/static/"
[ -f "$ROOT/README.md" ] && cp "$ROOT/README.md" "$STAGE/m4ctl/" || true
( cd "$STAGE" && zip -qr "$OUT/m4ctl.zip" m4ctl )
rm -rf "$STAGE"
echo "built $OUT/m4ctl.zip"
