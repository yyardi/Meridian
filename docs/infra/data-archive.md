# The data archive: prod postgres and tapes to Parquet, off the server

2026-10-07. The operator's rule: recorded data is never deleted; it is moved. The prod disk
(286 GB) filled on 2026-10-07 with postgres growing ~5.5 GB a day, so closed months leave the
server as Parquet files on the operator's machine and SSD.

**Tool.** `scripts/archive/export_run.sh <out_dir>` opens a compressed SSH tunnel to prod postgres
(port 5433 on the box's loopback; the address comes from `~/.meridian-server` and is never written
down) and runs `scripts/archive/export_postgres.py`, which needs `duckdb` (its `postgres`
extension installs on first use). Every table becomes `<schema>.<table>.parquet` (zstd), read-only
on prod, nothing written on the server's disk. A rerun resumes: verified tables are skipped, a file
whose verify was interrupted is verified in place, never pulled again.

**Verification, inside postgres** (`postgres_query` pushes the aggregate down; one row crosses
the tunnel): row count, `sum(id)`, total bytes of every text column, and for json/jsonb the bytes
of the text form on a deterministic 0.1% sample (`id % 997 = 0`). A deliberately truncated JSON
value fails it. A table still being written is compared on rows up to the export's highest id;
that does not settle tables whose writers hold transactions open (rows with lower ids commit
later), so the current month is a point-in-time copy until it closes.

**First run (2026-10-07):** 81 tables, ~250 GB in postgres → 4.2 GB of Parquet (book levels ~43×,
snapshots with raw JSON 60–130×); 79 verified exactly, the two October partitions point-in-time.
Throughput ~150–350k rows/s; the 108 GB September snapshot partition took 47 min to copy and
4.5 min to verify. Tapes (`artifacts/reads`, 7.8 GB, mostly gzipped) copied with rsync.

**Monthly routine.** After a month closes: export, confirm the month's partitions verify, then —
only with the operator's yes — drop those partitions on prod. Keep a second copy somewhere other
than one SSD.

## Since 2026-11-15: the monthly archive runs itself

`scripts/archive/monthly_archive.sh` (prod crontab, 07:30Z on the 1st) exports last month's
`market_snapshots` and `book_levels` ON the box (a container against the local Postgres; the Mac
tunnel dropped long COPYs) into `/opt/meridian/archive/YYYY-MM/`, verifies every table, writes
`sha256sums.txt` and pushes the result. With `--auto-drop` (the operator's standing yes,
2026-12-15) it then runs `drop_archived.sh YYYY-MM`, which refuses any table whose Parquet fails
its checksum or whose live row count moved since the export. `--ensure-only` runs daily at 08:15Z
and creates the next two months' partitions, so no month lands in DEFAULT again (November did).

Archived so far: market_snapshots and book_levels from 2026-07-31 to 2026-11-30, and
quote_v2_observations (dropped from Postgres whole). Copies: `/opt/meridian/archive` on the box and
`~/MeridianArchive` on the Mac (checksums matched). The box copy alone sits on a volume with
DeleteOnTermination = true: keep a second copy off it.

## Reading archived data back

Algorithms and research reads use `core/archive.py`, which needs `duckdb`:

```python
from core import archive
con = archive.connect("market_snapshots", "2026-10-15", "2026-12-10", where="market_slug LIKE 'asc-nfl-%'")
df = con.sql("SELECT captured_at, market_slug, best_bid, best_ask FROM t").df()
# or: archive.load("book_levels", start, end, columns="captured_at, side, price, quantity")
```

Archived months come from Parquet, later months from Postgres (with a month-boundary floor so the
partitions prune), as one view `t`, each row once. Only manifest rows marked `yes` count;
`merge_stage.*`, `*_preswap` and empty files are ignored. The archive root is
`MERIDIAN_ARCHIVE_DIR`, else `/opt/meridian/archive`, else `~/MeridianArchive`; the Postgres side
is `MERIDIAN_ARCHIVE_PG_DSN`, else `DATABASE_URL`. Measured 2026-12-15 on the Mac: one NFL hour
from Parquet in 0.1 s; a Nov 30 to Dec 1 window, half Parquet and half live Postgres, in 2.3 s.

A tool that needs a month back IN Postgres: `scripts/archive/restore_month.py <table> YYYY-MM`
loads it as `archive_restore.<table>_<yyyymm>` (never into the live table), checks the row count,
and refuses without room for it plus 20 GB. `--drop` removes it.
