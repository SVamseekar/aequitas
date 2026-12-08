import io
import zipfile

import duckdb

import aequitas.core.gtfs_tables as gt


def _rows(zf, spill, monkeypatch):
    monkeypatch.setattr(gt, "SPILL_TO_FILE", spill)
    db = duckdb.connect()
    gt.FeedTables(db).stop_times(zf, "stop_times.txt")
    return db.execute("SELECT * FROM stop_times ORDER BY row_id").fetchall()


def test_temp_file_path_matches_pipe_path(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "stop_times.txt",
            "﻿trip_id,stop_id,stop_sequence,departure_time\n"
            'T1,S1,1,08:00:00\nT1,"S,2",2,25:10:00\nT2,S3\n',
        )
    zf = zipfile.ZipFile(buf)
    piped = _rows(zf, False, monkeypatch)
    spilled = _rows(zf, True, monkeypatch)
    assert spilled == piped
    assert len(spilled) == 3


def test_pipe_path_not_found_falls_back_to_temp_file(monkeypatch):
    # macOS /dev/fd lookups can miss under concurrent fd churn; the rows must still load.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("stop_times.txt", "trip_id,stop_id,stop_sequence,departure_time\n"
                   + "".join(f"T{i},S{i},1,08:00:00\n" for i in range(20000)))
    zf = zipfile.ZipFile(buf)
    expected = _rows(zf, True, monkeypatch)
    real = gt.FeedTables._read_rows

    def flaky(self, path, header):
        if path.startswith("/dev/fd/"):
            raise duckdb.IOException(f'No files found that match the pattern "{path}"')
        real(self, path, header)

    monkeypatch.setattr(gt.FeedTables, "_read_rows", flaky)
    assert _rows(zf, False, monkeypatch) == expected
    assert len(expected) == 20000
