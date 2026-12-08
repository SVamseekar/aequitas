"""Run-scoped, lazy DuckDB tables for large members of a single GTFS archive."""

import csv
import os
import shutil
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import duckdb

CLOCK_PATTERN = r"^\s*(\d+):([0-5]\d):([0-5]\d)\s*$"
# Windows has no /dev/fd, so ZIP members are spilled to a temporary file there.
SPILL_TO_FILE = os.name == "nt"


class FeedTables:
    def __init__(self, db: duckdb.DuckDBPyConnection) -> None:
        self.db = db
        self.loaded: set[str] = set()

    def _read_rows(self, path: str, header: list[str]) -> None:
        self.db.read_csv(
            path, columns=dict.fromkeys(header, "VARCHAR"),
            header=False, auto_detect=False, parallel=False, delimiter=",",
            quotechar='"', escapechar='"',
            # Pad short rows with NULLs, as pandas does.
            strict_mode=False, null_padding=True,
        ).create_view("csv_rows", replace=True)

    @contextmanager
    def csv_rows(self, zf: ZipFile, member: str) -> Iterator[set[str]]:
        """Expose the remaining ZIP stream as a single-use DuckDB CSV scan."""
        if SPILL_TO_FILE:
            with self._spilled_rows(zf, member) as columns:
                yield columns
            return
        with ExitStack() as stack:
            try:
                columns = stack.enter_context(self._piped_rows(zf, member))
            except duckdb.IOException:
                # macOS can miss /dev/fd/N while other threads open and close descriptors.
                # Nothing was scanned yet, so a file copy of the member gives the same rows.
                columns = stack.enter_context(self._spilled_rows(zf, member))
            yield columns

    @contextmanager
    def _spilled_rows(self, zf: ZipFile, member: str) -> Iterator[set[str]]:
        with zf.open(member) as src, TemporaryDirectory() as tmp:
            header = next(csv.reader([src.readline().decode("utf-8-sig")]))
            body = Path(tmp) / "rows.csv"
            with body.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            try:
                self._read_rows(body.as_posix(), header)
                yield set(header)
            finally:
                self.db.execute("DROP VIEW IF EXISTS csv_rows")

    @contextmanager
    def _piped_rows(self, zf: ZipFile, member: str) -> Iterator[set[str]]:
        with zf.open(member) as src, ThreadPoolExecutor(max_workers=1) as worker:
            header = next(csv.reader([src.readline().decode("utf-8-sig")]))
            read_fd, write_fd = os.pipe()

            def inflate() -> None:
                with os.fdopen(write_fd, "wb") as dst:
                    try:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
                    except BrokenPipeError:
                        # A projection can skip the member, or the reader can fail.
                        pass

            writer = worker.submit(inflate)
            try:
                self._read_rows(f"/dev/fd/{read_fd}", header)
                yield set(header)
            finally:
                os.close(read_fd)
                self.db.execute("DROP VIEW IF EXISTS csv_rows")
                writer.result()

    def stop_times(self, zf: ZipFile, member: str) -> None:
        if "stop_times" in self.loaded:
            return
        with self.csv_rows(zf, member) as columns:
            trip = "coalesce(trip_id, '')" if "trip_id" in columns else "''"
            stop = "coalesce(stop_id, '')" if "stop_id" in columns else "''"
            seq = (
                "nullif(try_cast(stop_sequence AS DOUBLE), 'NaN'::DOUBLE)"
                if "stop_sequence" in columns else "NULL::DOUBLE"
            )
            clock = "departure_time" if "departure_time" in columns else "NULL::VARCHAR"
            # Assign the ordinal before any join or sort. It breaks sequence ties
            # and makes a capped sample a prefix of the original file.
            self.db.execute(f"""
                CREATE TABLE stop_times AS
                SELECT row_id, trip_id, stop_id, seq,
                       try_cast(t.h AS BIGINT) * 3600 + try_cast(t.m AS BIGINT) * 60
                         + try_cast(t.s AS BIGINT) AS sec
                FROM (
                    SELECT row_number() OVER () - 1 AS row_id, {trip} AS trip_id,
                           {stop} AS stop_id, {seq} AS seq,
                           regexp_extract({clock}, '{CLOCK_PATTERN}', ['h','m','s']) AS t
                    FROM csv_rows
                )
            """)
        self.loaded.add("stop_times")

    def text_table(self, zf: ZipFile, member: str) -> duckdb.DuckDBPyRelation:
        """Keep GTFS identifiers as written, including leading zeros."""
        name = Path(member).stem.lower()
        if name not in self.loaded:
            with self.csv_rows(zf, member):
                self.db.table("csv_rows").create(name)
            self.loaded.add(name)
        return self.db.table(name)

    def shape_distances(self, zf: ZipFile, member: str) -> None:
        if "shape_distances" in self.loaded:
            return
        with self.csv_rows(zf, member) as columns:
            if {"shape_id", "shape_dist_traveled"} <= columns:
                self.db.execute("""
                    CREATE TABLE shape_distances AS
                    SELECT shape_id,
                           max(nullif(try_cast(shape_dist_traveled AS DOUBLE), 'NaN'::DOUBLE))
                               AS metres
                    FROM csv_rows GROUP BY shape_id
                """)
            else:
                self.db.execute("CREATE TABLE shape_distances(shape_id VARCHAR, metres DOUBLE)")
        self.loaded.add("shape_distances")


_active: ContextVar[tuple[object, FeedTables] | None] = ContextVar("gtfs_tables", default=None)


def _archive_key(source: Path | ZipFile) -> object:
    """Identify an archive by path, size and mtime, so a replaced file is read again."""
    path = source.filename if isinstance(source, ZipFile) else source
    if path is None:
        return source
    resolved = Path(path).resolve()
    if not resolved.exists():
        return resolved
    stat = resolved.stat()
    return resolved, stat.st_size, stat.st_mtime_ns


@contextmanager
def feed_tables(source: Path | ZipFile) -> Iterator[FeedTables]:
    """Share tables across stages for this archive, including standalone callers."""
    key = _archive_key(source)
    active = _active.get()
    if active is not None and active[0] == key:
        yield active[1]
        return
    with TemporaryDirectory(prefix="aequitas_gtfs_") as scratch:
        with duckdb.connect(str(Path(scratch) / "feed.duckdb")) as db:
            db.execute("SET memory_limit = '4GB'")
            db.execute("SET preserve_insertion_order = true")
            tables = FeedTables(db)
            token = _active.set((key, tables))
            try:
                yield tables
            finally:
                _active.reset(token)
