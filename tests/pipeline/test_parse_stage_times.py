"""scripts/parse_stage_times.py on sample loguru logs."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "parse_stage_times.py"
_spec = importlib.util.spec_from_file_location("parse_stage_times", _PATH)
pst = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pst)


def _line(ts: str, msg: str) -> str:
    return f"2026-12-02 {ts} | INFO     | aequitas.mod:fn:1 - {msg}"


NL_LOG = [
    _line("10:00:00.000", "start"),
    _line("10:00:10.000", "Buurt geometry: 100 rows from x.zip"),
    _line("10:00:15.500", "SES-WOA join rate: 90.00%"),
    _line("10:00:15.600", "Building NL areas for mode=bus"),
    _line("10:01:15.600", "OVapi per-stop service rows (bus): 5"),
    _line("10:02:00.600", "OVapi network (bus): 10 agencies, HHI 1234, 345 routes"),
    _line("10:02:01.000", "NL n=5000 Noord-Holland=1 Groningen=2 differ=True"),
    "traceback noise without timestamp",
    _line("10:05:01.000", "Appended mode=bus (5 rows) to x"),
]


def test_marker_parse_netherlands():
    doc = pst.parse("netherlands", NL_LOG)
    assert doc["parse_source"] == "log_parse_markers"
    # No timer lines: stages are untimed (wall_s null); the gap is context, never a duration claim.
    assert all(s["wall_s"] is None and s["untimed"] is True for s in doc["stages"])
    got = {s["stage"]: s["gap_since_previous_marker_s"] for s in doc["stages"]}
    assert got["load_geometry"] == 10.0
    assert got["load_deprivation"] == 5.5
    assert got["load_gtfs[bus]"] == 60.1  # contiguous: starts at previous marker (10:00:15.500)
    assert got["build_areas+write_processed+network[bus]"] == 45.0
    assert got["tail"] == 180.0  # 10:02:01.000 -> 10:05:01.000
    assert doc["total_wall_s"] == 301.0  # the whole run is still measured
    assert all(s["source"] == "log_parse_markers" for s in doc["stages"])


def test_timed_stages_are_not_flagged_untimed():
    doc = pst.parse("england", [_line("09:00:00.000", "Stage 'ingest' complete in 12.3s — ok")])
    assert "untimed" not in doc["stages"][0] and doc["stages"][0]["wall_s"] == 12.3


def test_exact_timer_lines_win():
    lines = NL_LOG + [_line("10:05:02.000", "Timing netherlands/warehouse: wall 12.50s cpu 11.00s rss 900MB")]
    doc = pst.parse("netherlands", lines)
    assert doc["parse_source"] == "log_parse_timer"
    assert doc["stages"] == [
        {
            "country": "netherlands", "stage": "warehouse", "wall_s": 12.5, "cpu_s": 11.0,
            "peak_rss_mb": 900.0, "rows_in": None, "rows_out": None, "ok": True,
            "source": "log_parse_timer",
        }
    ]


def test_england_stage_report_lines():
    lines = [
        _line("09:00:00.000", "Stage 'ingest' complete in 12.3s — 3 checks PASS, status: OK"),
        _line("09:01:00.000", "Stage 'process' complete in 60.0s — 4 checks PASS, status: OK"),
    ]
    doc = pst.parse("england", lines)
    assert doc["parse_source"] == "log_parse_stage_report"
    assert [(s["stage"], s["wall_s"]) for s in doc["stages"]] == [("ingest", 12.3), ("process", 60.0)]


def test_no_markers_yields_total_only():
    doc = pst.parse("france", [_line("10:00:00.000", "a"), _line("10:00:03.000", "b")])
    assert doc["stages"] == []
    assert doc["total_wall_s"] == 3.0


def test_cli_main_writes_json(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("\n".join(NL_LOG))
    out = tmp_path / "out.json"
    assert pst.main(["--country", "netherlands", "--log", str(log), "--out", str(out)]) == 0
    assert '"parsed_from_log": true' in out.read_text()
