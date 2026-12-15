#!/usr/bin/env bash
# monthly_archive.sh [--month YYYY-MM] [--dry-run] [--ensure-only] [--auto-drop]
#
# The 1st of each month: make sure the next two months' partitions exist, export LAST month's
# market_snapshots and book_levels to verified Parquet on this box (scripts/archive/export_postgres.py
# in a throwaway container, against the local Postgres), and push the operator the result with the
# one command that drops them from Postgres. Recorded data is moved, never deleted (rule of
# 2026-10-06): without --auto-drop nothing leaves Postgres until the operator runs drop_archived.sh.
# --auto-drop (the operator's standing yes, 2026-12-15) runs drop_archived.sh right after a fully
# verified export; that script still refuses any table whose Parquet fails its checksum or whose row
# count moved since the export. Read archived months back with core/archive.py.
#
# Why it exists: the 2026-10-07 archive was a one-off, Postgres grew ~4-5 GB a day after it, and the
# 286 GB disk filled on 2026-11-12 and crashed Postgres. November also landed in the DEFAULT
# partitions because nothing created its partition; --ensure-only creates the months ahead.
#
# Installed on prod's crontab 2026-11-15:
#   30 7 1 * * sudo -n /opt/meridian/scripts/archive/monthly_archive.sh --auto-drop >> /opt/meridian/artifacts/reads/cron.log 2>&1
#   15 8 * * * sudo -n /opt/meridian/scripts/archive/monthly_archive.sh --ensure-only >> /opt/meridian/artifacts/reads/cron.log 2>&1
set -euo pipefail
M=/opt/meridian
ARCH=$M/archive
PARENTS="market_snapshots book_levels"
MIN_FREE_GB=10
MONTH=""; DRY=0; ENSURE_ONLY=0; AUTO_DROP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --month) MONTH=$2; shift 2;;
    --dry-run) DRY=1; shift;;
    --ensure-only) ENSURE_ONLY=1; shift;;
    --auto-drop) AUTO_DROP=1; shift;;
    *) echo "monthly_archive: unknown argument $1"; exit 2;;
  esac
done

sql() { docker exec -i meridian-postgres psql -U meridian -d meridian -v ON_ERROR_STOP=1 -tA -c "$1"; }
log() { echo "monthly_archive $(date -u +%FT%TZ): $*"; }
push() {   # push <title> <body>: the operator's ntfy topic from .env, never printed
  local topic server
  topic=$( (grep -E '^MERIDIAN_NTFY_TOPIC=' $M/.env || true) | head -1 | cut -d= -f2- | tr -d '"'"'"' ')
  server=$( (grep -E '^MERIDIAN_NTFY_SERVER=' $M/.env || true) | head -1 | cut -d= -f2- | tr -d '"'"'"' ')
  [ -n "$topic" ] || { log "no MERIDIAN_NTFY_TOPIC in .env; not pushed: $1"; return 0; }
  [ "$DRY" = 1 ] && { log "would push: $1 | $2"; return 0; }
  curl -s -m 20 -H "Title: $1" -d "$2" "${server:-https://ntfy.sh}/$topic" >/dev/null || log "push failed: $1"
}
# A CREATE ... PARTITION OF needs an exclusive lock on the parent, and a recorder holds its write
# transaction open for a whole sweep: on Sunday 2026-11-15 sixty 3-s waits never got in. Each try
# waits up to 20 s (writers queue behind it that long, no longer), and the daily --ensure-only run
# goes at 08:15Z, when no game is live, so a month gets two weeks of quiet chances before it starts.
locked() {
  local i out
  for i in $(seq 1 40); do
    if out=$(docker exec -i meridian-postgres psql -U meridian -d meridian -v ON_ERROR_STOP=1 -tA \
               -c "SET lock_timeout = 20000; $1" 2>&1); then return 0; fi
    echo "$out" | grep -q "lock timeout" || { echo "$out"; return 1; }
    sleep 5
  done
  echo "lock not obtained after 40 tries"; return 1
}

# -- 1. the months ahead -------------------------------------------------------------------------
for k in 1 2; do
  ms=$(date -u -d "$(date -u +%Y-%m-01) +$k month" +%Y-%m-01)
  me=$(date -u -d "$ms +1 month" +%Y-%m-01)
  for p in $PARENTS; do
    name="${p}_y$(date -u -d "$ms" +%Y)m$(date -u -d "$ms" +%m)"
    if [ "$(sql "SELECT to_regclass('public.$name') IS NOT NULL")" = "t" ]; then continue; fi
    if [ "$DRY" = 1 ]; then log "would create $name"; continue; fi
    if locked "CREATE TABLE public.$name PARTITION OF public.$p FOR VALUES FROM ('$ms') TO ('$me')"; then
      log "created $name"
    else
      log "could not create $name"; push "Meridian: partition $name not created" "DEFAULT may hold its rows; see cron.log"
    fi
  done
done
[ "$ENSURE_ONLY" = 1 ] && exit 0

# -- 2. which tables hold last month -------------------------------------------------------------
[ -n "$MONTH" ] || MONTH=$(date -u -d "$(date -u +%Y-%m-01) -1 month" +%Y-%m)
lo="$MONTH-01"; hi=$(date -u -d "$lo +1 month" +%Y-%m-01)
if [ "$(date -u -d "$hi" +%s)" -gt "$(date -u +%s)" ]; then
  log "$MONTH is not over; nothing to archive"; exit 0
fi
tag="y$(date -u -d "$lo" +%Y)m$(date -u -d "$lo" +%m)"
TABLES=""
if [ "$(sql "SELECT to_regclass('public.market_snapshots_$tag') IS NOT NULL")" = "t" ]; then
  for p in $PARENTS; do TABLES="$TABLES,public.${p}_$tag"; done
else
  # No partition of its own: the month went to DEFAULT. Archive DEFAULT only if it holds that month
  # and nothing else, so the drop that follows cannot take another month's rows with it.
  for p in $PARENTS; do
    range=$(sql "SELECT coalesce(min(captured_at) >= timestamptz '$lo' AND max(captured_at) < timestamptz '$hi', true) FROM public.${p}_default")
    if [ "$range" != "t" ]; then
      log "${p}_default holds rows outside $MONTH; refusing"
      push "Meridian archive $MONTH refused" "${p}_default holds rows outside $MONTH; needs a hand"
      exit 1
    fi
    TABLES="$TABLES,public.${p}_default"
  done
fi
TABLES=${TABLES#,}
log "$MONTH lives in: $TABLES"

# -- 3. room on disk ------------------------------------------------------------------------------
free=$(df --output=avail -BG / | tail -1 | tr -dc 0-9)
if [ "$free" -lt "$MIN_FREE_GB" ]; then
  log "only ${free} GB free; refusing to export"
  push "Meridian archive $MONTH refused" "only ${free} GB free on the box"
  exit 1
fi
[ "$DRY" = 1 ] && { log "would export $TABLES to $ARCH/$MONTH"; exit 0; }

# -- 4. export and verify -------------------------------------------------------------------------
OUT=$ARCH/$MONTH
mkdir -p "$OUT" "$ARCH/tmp"
API=$(docker inspect meridian-api --format "{{.Config.Image}}")
docker run --rm --name "archive-$MONTH" --memory 2500m --network meridian_default \
  -v "$ARCH":/arch -v "$M/scripts/archive":/code:ro \
  -e DUCKDB_TMP=/arch/tmp -e DUCKDB_THREADS=1 -e DUCKDB_MEM=2GB -e ROW_GROUP_SIZE=100000 \
  -e ONLY="$TABLES" -e PG_DSN="host=postgres port=5432 dbname=meridian user=meridian password=meridian" \
  "$API" sh -c "pip install -q duckdb >/arch/$MONTH/pip.log 2>&1 && python /code/export_postgres.py /arch/$MONTH" \
  >> "$OUT/export.log" 2>&1 || true

ok=1; lines=""
for t in ${TABLES//,/ }; do
  row=$(grep -P "^$t\t" "$OUT/manifest.tsv" | grep -P "\tyes\t" | tail -1 || true)
  if [ -z "$row" ] || [ ! -f "$OUT/$t.parquet" ]; then ok=0; lines="$lines $t: NOT verified;"; continue; fi
  lines="$lines $(echo "$row" | awk -F'\t' '{printf "%s %.1fM rows %.1f GB -> %.0f MB;", $1, $2/1e6, $4/1e9, $3/1e6}')"
done
(cd "$OUT" && sha256sum ./*.parquet > sha256sums.txt)
if [ "$ok" = 1 ] && [ "$AUTO_DROP" = 1 ]; then
  log "verified:$lines dropping from Postgres"
  $M/scripts/archive/drop_archived.sh "$MONTH" > "$OUT/drop.log" 2>&1 || true
  dropped=$(grep -c ": dropped" "$OUT/drop.log" || true)
  log "drop: $(tr '\n' ' ' < "$OUT/drop.log")"
  push "Meridian archive $MONTH: verified, ${dropped} dropped" "$lines $(tail -1 "$OUT/drop.log")"
elif [ "$ok" = 1 ]; then
  log "verified:$lines"
  push "Meridian archive $MONTH verified" "$lines Drop from Postgres: sudo $M/scripts/archive/drop_archived.sh $MONTH"
else
  log "incomplete:$lines"
  push "Meridian archive $MONTH incomplete" "$lines see $OUT/export.log"
  exit 1
fi
