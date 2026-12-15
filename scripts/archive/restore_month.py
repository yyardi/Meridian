"""Load an archived month back into Postgres, beside the live tables, for a tool that needs SQL.

    python scripts/archive/restore_month.py market_snapshots 2026-10            # restore
    python scripts/archive/restore_month.py market_snapshots 2026-10 --drop     # remove it again

Most reads never need this: core.archive.connect() reads archived months straight from Parquet.
This is for the rest. The month lands as archive_restore.<table>_<yyyymm>, never inside the live
partitioned table, so a restore cannot collide with what the recorders are writing and removing it
is one DROP. The row count is checked against the Parquet after the load; a mismatch drops the
half-loaded table and exits non-zero. A month expands roughly 25x from Parquet back into Postgres,
so the restore refuses unless the archive manifest's Postgres size fits in free space with 20 GB to
spare (the 286 GB box filled once, 2026-11-12, and Postgres crashed).

Runs where the archive and Postgres are both reachable: on the box (a container on the compose
network, MERIDIAN_ARCHIVE_PG_DSN="host=postgres port=5432 ...") or on the Mac over the tunnel.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from core import archive  # noqa: E402

HEADROOM_GB = 20


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("table", choices=archive.ARCHIVED_TABLES)
    ap.add_argument("month", help="YYYY-MM")
    ap.add_argument("--drop", action="store_true", help="remove a previous restore of this month")
    ap.add_argument("--root", default=None, help="archive root (default: core.archive.default_root())")
    ap.add_argument("--server-free-gb", type=float, default=None,
                    help="free GB on the Postgres host (df -h / on the box); required when not run on the box")
    a = ap.parse_args(argv)

    import duckdb
    target = f"{a.table}_{a.month.replace('-', '')}"
    con = duckdb.connect()
    con.execute("SET TimeZone='UTC'")
    con.execute("INSTALL postgres")
    con.execute("LOAD postgres")
    con.execute(f"ATTACH '{archive.pg_dsn()}' AS pg (TYPE postgres)")
    con.execute("CALL postgres_execute('pg', 'CREATE SCHEMA IF NOT EXISTS archive_restore')")

    if a.drop:
        con.execute(f"CALL postgres_execute('pg', 'DROP TABLE IF EXISTS archive_restore.{target}')")
        print(f"archive_restore.{target}: dropped")
        return 0

    files = [f for f in archive.catalog(a.root) if f.table == a.table and f.start.strftime("%Y-%m") <= a.month <= f.end.strftime("%Y-%m")]
    if not files:
        print(f"{a.table} {a.month}: not in the archive under {a.root or archive.default_root()}")
        return 1
    lo = archive.month_start(archive._ts(f"{a.month}-01"))
    hi = archive.next_month(lo)
    paths = ", ".join(f"'{f.path}'" for f in files)
    tc = archive.TIME_COLUMN[a.table]
    src = (f"SELECT * FROM read_parquet([{paths}], union_by_name=true) "
           f"WHERE {tc} >= TIMESTAMPTZ '{archive._iso(lo)}' AND {tc} < TIMESTAMPTZ '{archive._iso(hi)}'")
    want = con.execute(f"SELECT count(*) FROM ({src})").fetchone()[0]

    need_gb = sum(os.path.getsize(f.path) for f in files) * 25 / 1e9
    on_box = os.path.exists("/opt/meridian")
    free_gb = shutil.disk_usage("/").free / 1e9 if on_box else a.server_free_gb
    if free_gb is None:
        print("refused: not on the box, so this disk is not Postgres's; pass --server-free-gb from df on the box")
        return 1
    if free_gb < need_gb + HEADROOM_GB:
        print(f"refused: ~{need_gb:.0f} GB needed, {free_gb:.0f} GB free, {HEADROOM_GB} GB headroom kept")
        return 1

    print(f"restoring {want:,} rows of {a.table} {a.month} into archive_restore.{target} ...", flush=True)
    con.execute(f"CREATE TABLE pg.archive_restore.{target} AS {src}")
    got = con.execute(f"SELECT * FROM postgres_query('pg', 'SELECT count(*) FROM archive_restore.{target}')").fetchone()[0]
    if got != want:
        con.execute(f"CALL postgres_execute('pg', 'DROP TABLE archive_restore.{target}')")
        print(f"MISMATCH: {got:,} rows landed vs {want:,} in Parquet; the partial table was dropped")
        return 1
    print(f"archive_restore.{target}: {got:,} rows, verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
