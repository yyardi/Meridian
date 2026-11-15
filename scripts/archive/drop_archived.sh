#!/usr/bin/env bash
# drop_archived.sh YYYY-MM
#
# The operator's yes to monthly_archive.sh: drops from Postgres the tables archived for that month,
# and only those that are provably in Parquet. For each table it requires a "yes" row in the month's
# manifest, its Parquet file, a matching line in sha256sums.txt, and a live row count equal to the
# manifest's (a table that changed since its export is refused, not dropped). A month partition is
# detached and dropped; an archived DEFAULT partition is swapped for a fresh empty DEFAULT in one
# transaction and the old one dropped. Recorders write every second, so each step retries short lock
# waits rather than queueing behind them.
set -euo pipefail
MONTH=${1:?usage: drop_archived.sh YYYY-MM}
OUT=/opt/meridian/archive/$MONTH
[ -f "$OUT/manifest.tsv" ] && [ -f "$OUT/sha256sums.txt" ] || { echo "no verified archive for $MONTH in $OUT"; exit 1; }

sql() { docker exec -i meridian-postgres psql -U meridian -d meridian -v ON_ERROR_STOP=1 -tA -c "$1"; }
locked() {
  local i out
  for i in $(seq 1 60); do
    if out=$(docker exec -i meridian-postgres psql -U meridian -d meridian -v ON_ERROR_STOP=1 -tA \
               -c "SET lock_timeout = 3000; $1" 2>&1); then return 0; fi
    echo "$out" | grep -q "lock timeout" || { echo "$out"; return 1; }
    sleep 2
  done
  echo "lock not obtained after 60 tries"; return 1
}

echo "before: $(df -h / | tail -1)"
(cd "$OUT" && sha256sum -c --quiet sha256sums.txt) || { echo "a Parquet file does not match its checksum; nothing dropped"; exit 1; }
for f in "$OUT"/public.*.parquet; do
  t=$(basename "$f" .parquet)                    # public.<table>
  name=${t#public.}
  row=$(grep -P "^$t\t" "$OUT/manifest.tsv" | grep -P "\tyes\t" | tail -1 || true)
  [ -n "$row" ] || { echo "$t: no verified manifest row; skipped"; continue; }
  [ "$(sql "SELECT to_regclass('$t') IS NOT NULL")" = "t" ] || { echo "$t: already gone"; continue; }
  want=$(echo "$row" | cut -f2)
  have=$(sql "SELECT count(*) FROM $t")
  [ "$have" = "$want" ] || { echo "$t: $have rows now vs $want archived; refused"; continue; }
  case "$name" in
    *_default)
      parent=${name%_default}
      locked "BEGIN; ALTER TABLE public.$parent DETACH PARTITION public.$name;
              ALTER TABLE public.$name RENAME TO ${name}_archived_${MONTH//-/};
              CREATE TABLE public.$name PARTITION OF public.$parent DEFAULT; COMMIT;" \
        && sql "DROP TABLE public.${name}_archived_${MONTH//-/}" && echo "$t: dropped (fresh DEFAULT in place)" ;;
    *)
      parent=${name%_y*}
      locked "ALTER TABLE public.$parent DETACH PARTITION $t" && sql "DROP TABLE $t" && echo "$t: dropped" ;;
  esac
done
echo "after:  $(df -h / | tail -1)"
