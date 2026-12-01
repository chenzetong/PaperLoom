#!/usr/bin/env bash
# WAL-consistent backup for PaperLoom Radar (plus reminder for AcadeMate data volume & env master key).
# Usage: PAPERLOOM_DATA=/path/to/data ./backup.sh /path/to/backup-dir
set -euo pipefail

DEST="${1:?Usage: PAPERLOOM_DATA=/path/to/data $0 <backup-dir>}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DEFAULT_DATA_1="$(cd "$SCRIPT_DIR/../.." && pwd)/data"
DEFAULT_DATA_2="$(cd "$SCRIPT_DIR/../../radar" && pwd)/data"

if [ -n "${PAPERLOOM_DATA:-}" ]; then
  RADAR_DATA="$PAPERLOOM_DATA"
elif [ -f "$DEFAULT_DATA_1/paperscroll.db" ]; then
  RADAR_DATA="$DEFAULT_DATA_1"
elif [ -f "$DEFAULT_DATA_2/paperscroll.db" ]; then
  RADAR_DATA="$DEFAULT_DATA_2"
else
  echo "ERROR: paperscroll.db not found. Set PAPERLOOM_DATA=/path/to/radar-data explicitly." >&2
  exit 1
fi

SRC_DB="$RADAR_DATA/paperscroll.db"
if [ ! -f "$SRC_DB" ]; then
  echo "ERROR: Source database does not exist: $SRC_DB" >&2
  exit 1
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="${DEST%/}/paperloom-backup-${STAMP}"
mkdir -p "$OUT"
chmod 700 "$OUT"

# 1. WAL-safe online SQLite snapshot (source opened strictly READ-ONLY so wrong paths never create empty DBs).
python3 - "$SRC_DB" "$OUT/paperscroll.db" <<'PY'
import sqlite3, sys
from urllib.parse import quote

src_uri = "file:" + quote(sys.argv[1], safe="/:") + "?mode=ro"
src = sqlite3.connect(src_uri, uri=True, timeout=30)
dst = sqlite3.connect(sys.argv[2])
try:
    tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"papers", "paper_links", "bridge_state"}
    missing = required - tables
    if missing:
        raise SystemExit(f"ERROR: Source DB failed schema validation; missing tables: {sorted(missing)}")
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY

# 2. Preserve config and master encryption key (required to decrypt bridge tokens / VAPID / endpoints).
for f in config.json .master.key; do
  if [ -f "$RADAR_DATA/$f" ]; then
    cp -p "$RADAR_DATA/$f" "$OUT/$f"
  fi
done

echo "Radar backup created at: $OUT (source: $RADAR_DATA)"
if [ ! -f "$OUT/.master.key" ]; then
  echo "WARNING: No .master.key file found in $RADAR_DATA. If you supplied PAPERLOOM_MASTER_KEY via environment/.env, preserve it separately so backups remain decryptable!" >&2
fi
echo "Reminder: back up AcadeMate separately after stopping it so workspace.sqlite3 and .amp-instance.json remain consistent:"
echo "  docker stop paperloom-academate && docker run --rm --network none --entrypoint tar \\"
echo "    --mount type=volume,source=paperloom_academate-data,target=/data,readonly \\"
echo "    academatepaper/server:local -C /data -czf - . > \"$OUT/academate-data.tar.gz\" && docker start paperloom-academate"
