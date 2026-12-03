"""StageTimer / run_timings: JSON schema, England StageReport feed, error path."""

from __future__ import annotations

import json
import re

import pytest

from aequitas.core.timing import StageTimer, record_stage, run_timings

STAGE_KEYS = {"country", "stage", "wall_s", "cpu_s", "peak_rss_mb", "rows_in", "rows_out", "ok", "source"}
TOP_KEYS = {"schema_version", "country", "started_at", "total_wall_s", "git", "machine", "data_dir", "stages"}


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    return tmp_path


def _only_json(data_dir):
    files = list((data_dir / "logs" / "timings").glob("*.json"))
    assert len(files) == 1
    return files[0], json.loads(files[0].read_text())


def test_json_schema_and_filename(data_dir):
    with run_timings("ireland"):
        with StageTimer("ireland", "load_gtfs", rows_in=10) as t:
            t.rows_out = 7
        with StageTimer("ireland", "warehouse"):
            pass
    path, doc = _only_json(data_dir)
    assert re.fullmatch(r"ireland-\d{8}T\d{6}Z\.json", path.name)
    assert TOP_KEYS <= set(doc)
    assert doc["schema_version"] == 1
    assert doc["country"] == "ireland"
    assert {"rev", "dirty"} <= set(doc["git"])
    assert {"platform", "cpu_count", "python", "mem_gb"} <= set(doc["machine"])
    assert [s["stage"] for s in doc["stages"]] == ["load_gtfs", "warehouse"]
    first = doc["stages"][0]
    assert set(first) == STAGE_KEYS
    assert first["rows_in"] == 10 and first["rows_out"] == 7
    assert first["wall_s"] >= 0 and first["cpu_s"] >= 0 and first["peak_rss_mb"] > 0
    assert first["ok"] is True
    assert doc["stages"][1]["rows_in"] is None


def test_failed_stage_recorded_and_json_still_written(data_dir):
    with pytest.raises(ValueError):
        with run_timings("france"):
            with StageTimer("france", "boom"):
                raise ValueError("x")
    _, doc = _only_json(data_dir)
    assert doc["stages"][0]["stage"] == "boom"
    assert doc["stages"][0]["ok"] is False


def test_timer_outside_run_is_noop_and_writes_nothing(data_dir):
    with StageTimer("france", "solo") as t:
        pass
    assert t.wall_s >= 0
    assert not (data_dir / "logs").exists()


def test_start_stop_pair(data_dir):
    with run_timings("netherlands"):
        t = StageTimer("netherlands", "geo").start()
        t.rows_out = 3
        t.stop()
    _, doc = _only_json(data_dir)
    assert doc["stages"][0]["rows_out"] == 3


def test_england_stage_report_feeds_same_json(data_dir):
    from aequitas.pipeline._stages import StageReport

    with run_timings("england"):
        StageReport("ingest", 1.5, [], 2, 0).log()
    _, doc = _only_json(data_dir)
    s = doc["stages"][0]
    assert (s["country"], s["stage"], s["wall_s"], s["source"]) == ("england", "ingest", 1.5, "stage_report")
    assert set(s) == STAGE_KEYS


def test_nested_run_reuses_outer(data_dir):
    with run_timings("ireland"):
        with run_timings("ireland"):
            record_stage("ireland", "a", 1.0)
    _, doc = _only_json(data_dir)
    assert [s["stage"] for s in doc["stages"]] == ["a"]
