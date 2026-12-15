"""Read a table as one dataset across the Parquet archive and the live database.

Closed months of the big tables leave Postgres: scripts/archive/monthly_archive.sh exports each one
to verified Parquet (scripts/archive/export_postgres.py) and drops it. An algo or a research read
should not have to know where a month lives, so this module gives one view over both:

    from core import archive
    con = archive.connect("market_snapshots", "2026-10-15", "2026-12-10",
                          where="market_slug LIKE 'asc-nfl-%'")
    df = con.sql("SELECT captured_at, market_slug, best_bid, best_ask FROM t").df()

Months covered by a verified archive file are read from Parquet with DuckDB; everything after the
last archived month is read from Postgres, with a month-boundary floor so the partitions prune
(Postgres prunes on a literal month boundary; a bare lower bound scanned every partition). Rows
come back exactly as recorded: same columns, same captured_at, raw JSON as text.

The archive root is MERIDIAN_ARCHIVE_DIR, else /opt/meridian/archive on the box, else
~/MeridianArchive on the operator's Mac. Only rows a manifest marks "yes" (verified against
Postgres) count; migration leftovers (merge_stage.*, *_preswap) and empty files are ignored, so a
month is never read twice. catalog.json beside the root caches each file's time range.

scripts/archive/restore_month.py loads a month back INTO Postgres for a tool that needs SQL there.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlparse

UTC = dt.timezone.utc

#: Tables whose closed months may live only in the archive, and the column that places a row in
#: time. Everything else is read from Postgres.
TIME_COLUMN = {"market_snapshots": "captured_at", "book_levels": "captured_at",
               "quote_v2_observations": "observed_at"}
ARCHIVED_TABLES = tuple(TIME_COLUMN)
#: Dropped from Postgres whole (2026-11-12, the QUOTE engine stopped in September): archive only.
ARCHIVE_ONLY = ("quote_v2_observations",)

_SUFFIX = re.compile(r"_(y\d{4}m\d{2}|default)$")


@dataclasses.dataclass(frozen=True)
class ArchiveFile:
    path: str
    table: str          # logical table: market_snapshots, book_levels, ...
    rows: int
    start: dt.datetime  # first captured_at in the file
    end: dt.datetime    # last captured_at in the file


def default_root() -> Path:
    env = os.environ.get("MERIDIAN_ARCHIVE_DIR")
    if env:
        return Path(env).expanduser()
    box = Path("/opt/meridian/archive")
    return box if box.is_dir() else Path("~/MeridianArchive").expanduser()


def logical_table(qualified: str) -> str | None:
    """public.market_snapshots_y2026m10 -> market_snapshots; None for what must never be read."""
    schema, _, name = qualified.partition(".")
    if schema != "public" or name.endswith("_preswap"):
        return None
    base = _SUFFIX.sub("", name)
    return base if base in ARCHIVED_TABLES else None


def _ts(v) -> dt.datetime:
    t = dt.datetime.fromisoformat(str(v).replace(" ", "T"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def catalog(root: Path | str | None = None, *, refresh: bool = False) -> list[ArchiveFile]:
    """Every verified, non-empty archive file of an archived table under ``root``."""
    import duckdb

    root = Path(root) if root else default_root()
    cache_path = root / "catalog.json"
    try:
        cache = {} if refresh else json.loads(cache_path.read_text())
    except (OSError, ValueError):
        cache = {}
    out, con, dirty = [], None, False
    for manifest in sorted(root.rglob("manifest.tsv")):
        lines = manifest.read_text().splitlines()
        for line in lines[1:] if lines and lines[0].startswith("table") else lines:
            cols = line.split("\t")
            if len(cols) < 5 or cols[4] != "yes" or int(cols[1] or 0) == 0:
                continue
            table = logical_table(cols[0])
            f = manifest.parent / f"{cols[0]}.parquet"
            if table is None or not f.exists():
                continue
            key = f"{f.relative_to(root)}:{f.stat().st_size}"
            if key not in cache:
                con = con or duckdb.connect()
                con.execute("SET TimeZone='UTC'")
                tc = TIME_COLUMN[table]
                lo, hi = con.execute(
                    f"SELECT min({tc})::varchar, max({tc})::varchar FROM '{f}'").fetchone()
                cache[key] = {"start": lo, "end": hi}
                dirty = True
            out.append(ArchiveFile(str(f), table, int(cols[1]), _ts(cache[key]["start"]), _ts(cache[key]["end"])))
    if dirty:
        try:
            cache_path.write_text(json.dumps(cache, indent=1, sort_keys=True))
        except OSError:
            pass                                    # a read-only archive still reads
    # the same rows exported twice (an archive taken again) are read once: keep the larger file
    best: dict[tuple, ArchiveFile] = {}
    for a in out:
        k = (a.table, a.start.strftime("%Y-%m"))
        if k not in best or a.rows > best[k].rows:
            best[k] = a
    return sorted(best.values(), key=lambda a: (a.table, a.start))


def month_start(t: dt.datetime) -> dt.datetime:
    return t.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month(t: dt.datetime) -> dt.datetime:
    m = month_start(t)
    return m.replace(year=m.year + (m.month == 12), month=m.month % 12 + 1)


def archived_until(files: list[ArchiveFile], table: str) -> dt.datetime | None:
    """The first instant NOT covered by the archive: the start of the month after the last
    archived month. Postgres is read from here on, so a month never comes from both."""
    ends = [a.end for a in files if a.table == table]
    return next_month(max(ends)) if ends else None


def pg_dsn() -> str:
    """libpq DSN for DuckDB's postgres extension, from MERIDIAN_ARCHIVE_PG_DSN or DATABASE_URL."""
    if os.environ.get("MERIDIAN_ARCHIVE_PG_DSN"):
        return os.environ["MERIDIAN_ARCHIVE_PG_DSN"]
    from core.storage.base import DEFAULT_DATABASE_URL
    u = urlparse(os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL))
    return (f"host={u.hostname} port={u.port or 5432} dbname={u.path.lstrip('/')} "
            f"user={unquote(u.username or '')} password={unquote(u.password or '')}")


def _iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f+00")


def connect(table: str, start, end, *, where: str | None = None, root=None,
            live: Callable | None = None, files: list[ArchiveFile] | None = None):
    """A DuckDB connection with view ``t``: ``table`` for start <= captured_at < end, archived
    months from Parquet and the rest from Postgres. ``where`` is extra SQL applied to both sides.
    ``live(con, sql_where) -> relation`` replaces the Postgres side (tests; another database)."""
    import duckdb

    start, end = _ts(start), _ts(end)
    tc = TIME_COLUMN.get(table, "captured_at")
    files = catalog(root) if files is None else files
    cut = archived_until(files, table)
    con = duckdb.connect()
    con.execute("SET TimeZone='UTC'")
    extra = f" AND ({where})" if where else ""
    parts = []
    arch = [a.path for a in files if a.table == table and a.end >= start and a.start < end]
    if arch:
        hi = min(end, cut) if cut else end
        paths = ", ".join(f"'{p}'" for p in arch)
        parts.append(f"SELECT * FROM read_parquet([{paths}], union_by_name=true) "
                     f"WHERE {tc} >= TIMESTAMPTZ '{_iso(start)}' AND {tc} < TIMESTAMPTZ '{_iso(hi)}'{extra}")
    lo = max(start, cut) if cut else start
    if lo < end and table not in ARCHIVE_ONLY:
        cond = (f"{tc} >= timestamptz '{_iso(month_start(lo))}' "          # month floor: prunes
                f"AND {tc} >= timestamptz '{_iso(lo)}' AND {tc} < timestamptz '{_iso(end)}'{extra}")
        if live is not None:
            con.register("live_rows", live(con, cond))
        else:
            con.execute("INSTALL postgres")
            con.execute("LOAD postgres")
            con.execute(f"ATTACH '{pg_dsn()}' AS pg (TYPE postgres, READ_ONLY)")
            sql = f"SELECT * FROM {table} WHERE {cond}".replace("'", "''")
            con.execute(f"CREATE TEMP VIEW live_rows AS SELECT * FROM postgres_query('pg', '{sql}')")
        parts.append("SELECT * FROM live_rows")
    if not parts:
        raise ValueError(f"nothing to read for {table} between {start} and {end}")
    con.execute("CREATE TEMP VIEW t AS " + " UNION ALL BY NAME ".join(f"({p})" for p in parts))
    return con


def load(table: str, start, end, *, columns: str = "*", where: str | None = None, **kw):
    """``connect`` then a pandas DataFrame of ``columns`` ordered by captured_at."""
    con = connect(table, start, end, where=where, **kw)
    return con.sql(f"SELECT {columns} FROM t ORDER BY {TIME_COLUMN.get(table, 'captured_at')}").df()
