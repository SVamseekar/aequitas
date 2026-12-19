"""Unit tests for TfL Unified API route trace ingestion (synthetic, no network)."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pandas as pd
import pytest

from aequitas.ingestion import tfl_routes as tfl


def _ref_haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return 2.0 * r * math.asin(math.sqrt(a))


class _FakeResponse:
    def __init__(self, status_code: int, payload: object = None, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self.headers = headers or {}
        self.content = b"" if payload is None else json.dumps(payload).encode("utf-8")


class _FakeSession:
    def __init__(self, responses: dict[str, list[_FakeResponse]]):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.calls: list[str] = []

    def get(self, url: str, **kwargs: object) -> _FakeResponse:
        self.calls.append(url)
        queue = self.responses.get(url)
        if not queue:
            return _FakeResponse(404)
        return queue.pop(0)

    def close(self) -> None:
        pass


def test_line_string_length_km_haversine_lon_lat_order():
    # Two segments along 51.5074 N (London): verify [lon, lat] ordering and Haversine sum
    p1 = [-0.1278, 51.5074]
    p2 = [-0.0878, 51.5074]
    p3 = [-0.0878, 51.5274]
    raw = json.dumps([[p1, p2, p3]])

    expected = _ref_haversine_km(51.5074, -0.1278, 51.5074, -0.0878) + _ref_haversine_km(
        51.5074, -0.0878, 51.5274, -0.0878
    )
    got = tfl.line_string_length_km(raw)
    assert got == pytest.approx(expected, rel=1e-9)

    # Guard against swapped lat/lon: at lat=51.5, 0.04 deg lon is ~2.77 km, NOT ~4.45 km
    assert 4.5 < got < 5.5


def test_line_string_length_km_empty_and_single_point_return_none():
    assert tfl.line_string_length_km(None) is None
    assert tfl.line_string_length_km("") is None
    assert tfl.line_string_length_km("[]") is None
    assert tfl.line_string_length_km(json.dumps([[[-0.12, 51.5]]])) is None
    assert tfl.line_string_length_km(json.dumps([[[-0.12, 51.5], [-0.12, 51.5]]])) is None
    assert tfl.line_string_length_km("not-json") is None


def test_fetch_and_load_tfl_bus_traces_records_manifest_and_longer_direction(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(tfl, "_sleep", lambda _: None)

    bus_routes_payload = [
        {"id": "b14", "name": "B14", "modeName": "bus"},
        {"id": "x99", "name": "X99", "modeName": "bus"},
    ]
    # Outbound is shorter (~2.77 km); inbound is longer (~5.54 km)
    b14_out = {"lineStrings": [json.dumps([[[-0.1278, 51.5074], [-0.0878, 51.5074]]])]}
    b14_in = {"lineStrings": [json.dumps([[[-0.1278, 51.5074], [-0.0478, 51.5074]]])]}
    x99_empty = {"lineStrings": []}

    session = _FakeSession(
        {
            tfl.TFL_BUS_ROUTES_URL: [_FakeResponse(200, bus_routes_payload)],
            tfl.TFL_ROUTE_SEQUENCE_URL.format(line_id="b14", direction="outbound"): [
                _FakeResponse(429, headers={"Retry-After": "0"}),
                _FakeResponse(200, b14_out),
            ],
            tfl.TFL_ROUTE_SEQUENCE_URL.format(line_id="b14", direction="inbound"): [
                _FakeResponse(200, b14_in),
            ],
            tfl.TFL_ROUTE_SEQUENCE_URL.format(line_id="x99", direction="outbound"): [
                _FakeResponse(200, x99_empty),
            ],
            tfl.TFL_ROUTE_SEQUENCE_URL.format(line_id="x99", direction="inbound"): [
                _FakeResponse(404),
            ],
        }
    )

    manifest = tfl.fetch_tfl_bus_traces(tmp_path, delay_s=0.0, session=session)
    assert manifest["n_lines"] == 2
    assert manifest["n_sequences_cached"] == 4
    assert manifest["length_rule"] == "longer_direction_haversine_km"
    assert len(manifest["download_date"]) == 10
    assert manifest["fetched_at"].endswith("+00:00")
    expected_routes_sha = hashlib.sha256((tmp_path / "bus_routes.json").read_bytes()).hexdigest()
    assert manifest["bus_routes_sha256"] == expected_routes_sha
    assert len(manifest["sequences_sha256"]) == 64

    # Re-running without refresh uses cache only (0 HTTP calls)
    calls_before = len(session.calls)
    tfl.fetch_tfl_bus_traces(tmp_path, delay_s=0.0, session=session)
    assert len(session.calls) == calls_before

    df = tfl.load_tfl_route_lengths(tmp_path)
    assert list(df.columns) == tfl.TFL_OUTPUT_COLUMNS
    b14 = df.loc[df["tfl_line_id"] == "b14"].iloc[0]
    expected_out = _ref_haversine_km(51.5074, -0.1278, 51.5074, -0.0878)
    expected_in = _ref_haversine_km(51.5074, -0.1278, 51.5074, -0.0478)
    assert b14["outbound_length_km"] == pytest.approx(expected_out, rel=1e-9)
    assert b14["inbound_length_km"] == pytest.approx(expected_in, rel=1e-9)
    assert b14["length_km"] == pytest.approx(expected_in, rel=1e-9)
    assert b14["mean_length_km"] == pytest.approx((expected_out + expected_in) / 2.0, rel=1e-9)
    assert b14["n_shapes"] == 2

    # Unmatched / empty trace stays NaN (null), never 0.0
    x99 = df.loc[df["tfl_line_id"] == "x99"].iloc[0]
    assert pd.isna(x99["length_km"])
    assert x99["n_shapes"] == 0


def _polyline_km(pts: list[list[float]]) -> float:
    return sum(
        _ref_haversine_km(p1[1], p1[0], p2[1], p2[0])
        for p1, p2 in zip(pts, pts[1:])
    )


def test_line_string_length_km_108_outbound_parallel_traces_takes_longest():
    # Shape of TfL 108_outbound: two alternative full traces sharing the same termini
    # (~9.0 km end-to-start gap, NOT chained). Must take max, not sum.
    trace_0 = [
        [-0.007304, 51.545518],
        [-0.017428, 51.528449],
        [-0.011496, 51.511281],
        [0.00342, 51.499745],
        [0.018157, 51.486327],
        [0.010856, 51.469977],
        [-0.013435, 51.465197],
        [-0.013161, 51.46487],
    ]
    trace_1 = [
        [-0.007304, 51.545518],
        [-0.020306, 51.525759],
        [-0.008138, 51.507937],
        [0.004825, 51.498624],
        [0.011911, 51.490373],
        [0.016704, 51.474539],
        [-0.013435, 51.465197],
        [-0.013161, 51.46487],
    ]
    len_0 = _polyline_km(trace_0)
    len_1 = _polyline_km(trace_1)
    assert len_0 != pytest.approx(len_1, abs=1e-3)

    got = tfl.line_string_length_km(json.dumps([trace_0, trace_1]))
    assert got == pytest.approx(max(len_0, len_1), rel=1e-9)
    assert got < len_0 + len_1 - 1.0


def test_line_string_length_km_chained_parts_within_50m_sum():
    # Part B starts ~22 m (~0.0002 deg lat) from Part A's end -> chained and summed.
    # Part C is an unrelated shorter alternative trace far away -> ignored vs longer chain.
    part_a = [[-0.1278, 51.5074], [-0.0878, 51.5074]]
    part_b = [[-0.0878, 51.5076], [-0.0478, 51.5076]]
    gap_m = _ref_haversine_km(51.5074, -0.0878, 51.5076, -0.0878) * 1000.0
    assert 10.0 < gap_m <= 50.0

    expected_chain = _polyline_km(part_a) + _polyline_km(part_b)
    got_chain = tfl.line_string_length_km(json.dumps([part_a, part_b]))
    assert got_chain == pytest.approx(expected_chain, rel=1e-9)

    part_alt = [[-0.1278, 51.5074], [-0.1178, 51.5074]]
    got_mixed = tfl.line_string_length_km(json.dumps([part_a, part_b, part_alt]))
    assert got_mixed == pytest.approx(expected_chain, rel=1e-9)

    # Gap > 50 m (~111 m) does NOT chain -> takes longest part instead of sum
    part_far = [[-0.0878, 51.5084], [-0.0278, 51.5084]]
    far_gap_m = _ref_haversine_km(51.5074, -0.0878, 51.5084, -0.0878) * 1000.0
    assert far_gap_m > 50.0
    got_unlinked = tfl.line_string_length_km(json.dumps([part_a, part_far]))
    assert got_unlinked == pytest.approx(max(_polyline_km(part_a), _polyline_km(part_far)), rel=1e-9)


def test_fetch_tfl_bus_traces_preserves_download_date_when_bus_routes_unchanged(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(tfl, "_sleep", lambda _: None)
    bus_routes_payload = [{"id": "b14", "name": "B14", "modeName": "bus"}]
    b14_seq = {"lineStrings": [json.dumps([[[-0.1278, 51.5074], [-0.0878, 51.5074]]])]}

    session = _FakeSession(
        {
            tfl.TFL_BUS_ROUTES_URL: [
                _FakeResponse(200, bus_routes_payload),
                _FakeResponse(200, bus_routes_payload),
                _FakeResponse(200, bus_routes_payload + [{"id": "1", "name": "1", "modeName": "bus"}]),
            ],
            tfl.TFL_ROUTE_SEQUENCE_URL.format(line_id="b14", direction="outbound"): [
                _FakeResponse(200, b14_seq),
                _FakeResponse(200, b14_seq),
                _FakeResponse(200, b14_seq),
            ],
            tfl.TFL_ROUTE_SEQUENCE_URL.format(line_id="b14", direction="inbound"): [
                _FakeResponse(404),
                _FakeResponse(404),
                _FakeResponse(404),
            ],
            tfl.TFL_ROUTE_SEQUENCE_URL.format(line_id="1", direction="outbound"): [
                _FakeResponse(200, b14_seq),
            ],
            tfl.TFL_ROUTE_SEQUENCE_URL.format(line_id="1", direction="inbound"): [
                _FakeResponse(404),
            ],
        }
    )

    manifest = tfl.fetch_tfl_bus_traces(tmp_path, delay_s=0.0, session=session)
    # Backdate original download_date in manifest & sidecar
    manifest["download_date"] = "2026-01-15"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    meta_path = tmp_path / "bus_routes.json.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["stamp"] = "2026-01-15"
    meta["fetched_at"] = "2026-01-15T09:00:00+00:00"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    # Cache-only rerun keeps original download_date
    rerun = tfl.fetch_tfl_bus_traces(tmp_path, delay_s=0.0, session=session)
    assert rerun["download_date"] == "2026-01-15"
    assert json.loads(meta_path.read_text(encoding="utf-8"))["stamp"] == "2026-01-15"

    # Refresh returning identical bus_routes.json also keeps original download_date
    same_refresh = tfl.fetch_tfl_bus_traces(tmp_path, refresh=True, delay_s=0.0, session=session)
    assert same_refresh["download_date"] == "2026-01-15"

    # Refresh returning changed bus_routes.json updates download_date to today
    changed_refresh = tfl.fetch_tfl_bus_traces(tmp_path, refresh=True, delay_s=0.0, session=session)
    assert changed_refresh["download_date"] != "2026-01-15"
    assert len(changed_refresh["download_date"]) == 10


def test_load_tfl_route_lengths_missing_cache_returns_empty(tmp_path: Path):
    df = tfl.load_tfl_route_lengths(tmp_path / "missing")
    assert df.empty
    assert list(df.columns) == tfl.TFL_OUTPUT_COLUMNS
