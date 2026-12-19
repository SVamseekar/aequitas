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


def test_macos_reads_through_a_file_not_dev_fd() -> None:
    import sys

    assert gt.SPILL_TO_FILE is (sys.platform == "darwin" or gt.os.name == "nt")
