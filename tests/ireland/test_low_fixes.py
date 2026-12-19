from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from shapely.geometry import LineString, box

from aequitas.ireland.demographics import apply_pm25_residuals
from aequitas.ireland.network import _in_country_km, _saps_urban_rural, _shape_km, _trace_km
from aequitas.ireland.process import load_tfi_stop_times_sample
from tests.ireland import test_network

files = test_network.files  # shared GTFS fixture
_write_feed = test_network._write_feed


def test_negative_residual_keeps_official_grid_value() -> None:
    grid = pd.Series([1.0, 8.0, np.nan, 5.0])
    offsets = pd.Series([-1.5, -0.5, -2.0, np.nan])
    values, n_negative = apply_pm25_residuals(grid, offsets)
    # A corrected concentration below zero is impossible: keep the published grid cell.
    assert values.tolist()[:2] == pytest.approx([1.0, 7.5])
    assert pd.isna(values.iloc[2])
    assert values.iloc[3] == pytest.approx(5.0)
    assert n_negative == 1


def test_saps_fallback_without_category_or_guid_leaves_urban_rural_null(tmp_path: Path) -> None:
    no_category = tmp_path / "pxstat.csv"
    no_category.write_text("GUID,T1_1AGETT\nA,10\n")
    no_guid = tmp_path / "no_guid.csv"
    no_guid.write_text("SA_PUB2022,UR_Category\n001,1\n")
    assert _saps_urban_rural(no_category) is None
    assert _saps_urban_rural(no_guid) is None
    complete = tmp_path / "saps.csv"
    complete.write_text("SA_GUID_2022,UR_Category\nA,1\nB,6\nC,\n")
    lookup = _saps_urban_rural(complete)
    assert lookup is not None
    assert lookup.loc["a"] == "Urban" and lookup.loc["b"] == "Rural" and pd.isna(lookup.loc["c"])


def test_stop_service_drops_northern_ireland_without_county_file(
    tmp_path: Path, files: dict[str, str],
) -> None:
    stops = "stop_id,stop_lat,stop_lon\n001,53.4,-6.2\n002,53.4,-6.6\nNI,54.6,-5.93\n"
    files = {**files, "stops": stops}
    path = _write_feed(tmp_path / "tfi.zip", files)
    service = load_tfi_stop_times_sample(path)
    assert "NI" not in set(service["stop_id"])
    assert {"001", "002"} <= set(service["stop_id"])


def test_shape_subtracts_exactly_the_northern_ireland_stretch() -> None:
    from aequitas.ireland.constants import northern_ireland_outline

    # Dublin-Derry style corridor through NI with no NI calls; county union stops at 54.0.
    republic = box(-8.5, 52.0, -6.0, 54.0)
    transit = np.array([[-6.9, 53.9], [-7.0, 54.6], [-7.3, 55.0]])
    expected = _trace_km(transit) - _in_country_km(
        LineString(transit).intersection(northern_ireland_outline())
    )
    assert 0 < _shape_km(transit, republic, must_clip=False) == pytest.approx(expected)
    assert _shape_km(transit, republic, must_clip=False) < _trace_km(transit)
    inside = np.array([[-6.8, 53.5], [-6.2, 53.5]])
    assert _shape_km(inside, republic, must_clip=False) == pytest.approx(_trace_km(inside))
    assert _shape_km(transit, None, must_clip=False) == pytest.approx(_trace_km(transit))


@pytest.mark.parametrize(
    "trace",
    [
        [[-6.40, 53.95], [-6.30, 54.07], [-6.20, 53.95]],  # north Louth sliver (Cooley)
        [[-7.45, 55.08], [-7.40, 55.25], [-7.55, 55.15]],  # Inishowen, Donegal
        [[-6.3, 53.3], [-6.05, 53.35], [-6.3, 53.4]],  # Dublin Bay
    ],
)
def test_republic_slivers_outside_generalised_counties_keep_full_length(
    trace: list[list[float]],
) -> None:
    xy = np.array(trace)
    republic = box(-8.5, 52.0, -6.35, 53.9)  # deliberately misses all three slivers
    assert _shape_km(xy, republic, must_clip=False) == pytest.approx(_trace_km(xy))


@pytest.mark.parametrize(
    ("name", "lat", "lon", "inside"),
    [
        ("Belfast", 54.597, -5.930, True), ("Newry", 54.176, -6.338, True),
        ("Derry", 54.997, -7.309, True), ("Monaghan", 54.249, -6.968, False),
        ("Carlingford", 54.040, -6.188, False), ("Letterkenny", 54.950, -7.734, False),
        ("Clones", 54.179, -7.231, False), ("Castleblayney", 54.120, -6.737, False),
        ("Belturbet", 54.101, -7.448, False), ("Dundalk", 54.005, -6.404, False),
    ],
)
def test_official_outline_places_border_towns(
    name: str, lat: float, lon: float, inside: bool,
) -> None:
    from aequitas.ireland.constants import in_northern_ireland

    assert in_northern_ireland(lat, lon) is inside, name
