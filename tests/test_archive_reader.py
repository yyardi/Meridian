"""core.archive: one view of a table across the Parquet archive and Postgres.

Each test pins a way the union could silently double-count or drop a month: an unverified or
leftover file read as data, a re-exported month read twice, the live side overlapping the archive,
or the filter applied to one side only.
"""
import datetime as dt

import pytest

duckdb = pytest.importorskip("duckdb")
from core import archive  # noqa: E402

HEADER = "table\trows\tparquet_bytes\tpostgres_bytes\tverified\tseconds\n"


def _month(con, path, start, n, slug_prefix="asc-nfl-a", first_id=1):
    """n rows one hour apart from `start`, written to `path` as Parquet."""
    con.execute(f"""COPY (SELECT {first_id} + i AS id,
                                 TIMESTAMPTZ '{start}' + i * INTERVAL 1 HOUR AS captured_at,
                                 '{slug_prefix}-' || (i % 3) AS market_slug, 0.5 AS best_bid
                          FROM range({n}) t(i)) TO '{path}' (FORMAT parquet)""")


@pytest.fixture
def root(tmp_path):
    con = duckdb.connect()
    con.execute("SET TimeZone='UTC'")
    oct_dir = tmp_path / "2026-11-12" / "postgres"
    nov_dir = tmp_path / "2026-11"
    old_dir = tmp_path / "2026-10-07" / "postgres"
    for d in (oct_dir, nov_dir, old_dir):
        d.mkdir(parents=True)
    _month(con, oct_dir / "public.market_snapshots_y2026m10.parquet", "2026-10-01 00:00:00+00", 10)
    _month(con, nov_dir / "public.market_snapshots_default.parquet", "2026-11-01 00:00:00+00", 12, first_id=100)
    # a partial October export that failed verification, a migration leftover, an empty default
    _month(con, old_dir / "public.market_snapshots_y2026m10.parquet", "2026-10-01 00:00:00+00", 4)
    _month(con, old_dir / "merge_stage.market_snapshots.parquet", "2026-10-01 00:00:00+00", 7)
    _month(con, old_dir / "public.market_snapshots_default.parquet", "2026-10-01 00:00:00+00", 0)
    (oct_dir / "manifest.tsv").write_text(HEADER + "public.market_snapshots_y2026m10\t10\t1\t1\tyes\t1\n")
    (nov_dir / "manifest.tsv").write_text(HEADER + "public.market_snapshots_default\t12\t1\t1\tyes\t1\n")
    (old_dir / "manifest.tsv").write_text(
        HEADER + "public.market_snapshots_y2026m10\t4\t1\t1\tNO\t1\n"
        + "merge_stage.market_snapshots\t7\t1\t1\tyes\t1\n"
        + "public.market_snapshots_default\t0\t1\t1\tyes\t1\n")
    return tmp_path


def _live(rows):
    """A stand-in for Postgres: December rows, filtered by the SQL the reader would send."""
    def live(con, cond):
        con.execute("CREATE TEMP TABLE pg_rows AS SELECT 1000 + i AS id, "
                    "TIMESTAMPTZ '2026-12-01 00:00:00+00' + i * INTERVAL 1 HOUR AS captured_at, "
                    "'asc-nfl-a-' || (i % 3) AS market_slug, 0.5 AS best_bid "
                    f"FROM range({rows}) t(i)")
        live.cond = cond
        return con.sql(f"SELECT * FROM pg_rows WHERE {cond}")
    return live


def test_only_verified_public_nonempty_files_are_catalogued(root):
    files = archive.catalog(root)
    assert [(f.table, f.start.month, f.rows) for f in files] == [("market_snapshots", 10, 10), ("market_snapshots", 11, 12)]


def test_the_live_side_starts_where_the_archive_ends(root):
    files = archive.catalog(root)
    assert archive.archived_until(files, "market_snapshots") == dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    assert archive.archived_until(files, "book_levels") is None


def test_a_range_across_archive_and_live_reads_each_row_once(root):
    live = _live(5)
    con = archive.connect("market_snapshots", "2026-10-31", "2026-12-02", root=root, live=live)
    ids = [r[0] for r in con.sql("SELECT id FROM t ORDER BY captured_at").fetchall()]
    assert ids == list(range(100, 112)) + list(range(1000, 1005))      # Nov archive, then Dec live
    assert "captured_at >= timestamptz '2026-12-01 00:00:00.000000+00'" in live.cond   # the month floor


def test_the_where_clause_applies_to_both_sides(root):
    con = archive.connect("market_snapshots", "2026-11-01", "2026-12-02", root=root, live=_live(6),
                          where="market_slug = 'asc-nfl-a-0'")
    assert {r[0] for r in con.sql("SELECT market_slug FROM t").fetchall()} == {"asc-nfl-a-0"}
    assert con.sql("SELECT count(*) FROM t").fetchone()[0] == 4 + 2


def test_a_range_inside_the_archive_never_touches_postgres(root):
    def live(con, cond):
        raise AssertionError("the live side was queried for an archived range")
    con = archive.connect("market_snapshots", "2026-10-01", "2026-11-01", root=root, live=live)
    assert con.sql("SELECT count(*) FROM t").fetchone()[0] == 10


def test_the_time_range_is_cached(root):
    archive.catalog(root)
    assert (root / "catalog.json").exists()
    assert len(archive.catalog(root)) == 2


def test_migration_leftovers_and_preswap_are_never_read():
    assert archive.logical_table("merge_stage.market_snapshots") is None
    assert archive.logical_table("public.book_levels_preswap") is None
    assert archive.logical_table("public.kalshi_snapshots") is None        # never archived: Postgres only
    assert archive.logical_table("public.book_levels_y2026m10") == "book_levels"
