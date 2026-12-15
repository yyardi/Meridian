#!/usr/bin/env bash
# drop_archived.sh YYYY-MM
#
# Removes from Postgres the tables archived for that month, and only those that are provably in
# Parquet. For each table it requires a "yes" row in the month's manifest, its Parquet file, a
# matching line in sha256sums.txt, and a live row count equal to the manifest's (a table that changed
# since its export is refused, not touched). Run by monthly_archive.sh --auto-drop after a verified
# export (the operator's standing yes, 2026-12-15), or by hand.
#
# The archived partition is TRUNCATEd, not detached: a DETACH needs an exclusive lock on the whole
# parent, which recorders mid-sweep never released on the evening of 2026-12-15 (60 tries); a
# TRUNCATE locks only that partition, which nothing writes to once its month is over. It frees the
# space the same and leaves an empty partition of a few kB. Each step retries short lock waits.
set -euo pipefail
MONTH=${1:?usage: drop_archived.sh YYYY-MM}
OUT=/opt/meridian/archive/$MONTH
[ -f "$OUT/manifest.tsv" ] && [ -f "$OUT/sha256sums.txt" ] || { echo "no verified archive for $MONTH in $OUT"; exit 1; }

sql() { docker exec -i meridian-postgres psql -U meridian -d meridian -v ON_ERROR_STOP=1 -tA -c "$1"; }
locked() {
  local i out
  for i in $(seq 1 60); do
    if out=$(docker exec -i meridian-postgres psql -U meridian -d meridian -v ON_ERROR_STOP=1 -tA \
               -c "SET lock_timeout = 5000; $1" 2>&1); then return 0; fi
    echo "$out" | grep -q "lock timeout" || { echo "$out"; return 1; }
    sleep 3
  done
  echo "lock not obtained after 60 tries"; return 1
}

echo "before: $(df -h / | tail -1)"
(cd "$OUT" && sha256sum -c --quiet sha256sums.txt) || { echo "a Parquet file does not match its checksum; nothing removed"; exit 1; }
for f in "$OUT"/public.*.parquet; do
  t=$(basename "$f" .parquet)                    # public.<table>
  row=$(grep -P "^$t\t" "$OUT/manifest.tsv" | grep -P "\tyes\t" | tail -1 || true)
  [ -n "$row" ] || { echo "$t: no verified manifest row; skipped"; continue; }
  [ "$(sql "SELECT to_regclass('$t') IS NOT NULL")" = "t" ] || { echo "$t: already gone"; continue; }
  want=$(echo "$row" | cut -f2)
  have=$(sql "SELECT count(*) FROM $t")
  [ "$have" = "0" ] && { echo "$t: already empty"; continue; }
  [ "$have" = "$want" ] || { echo "$t: $have rows now vs $want archived; refused"; continue; }
  locked "TRUNCATE $t" && echo "$t: dropped (truncated $want rows; the Parquet holds them)"
done
echo "after:  $(df -h / | tail -1)"
