"""England scheme inputs stay separate from the timetable's departure counts."""

import pandas as pd
import pytest

from aequitas.analytics.appraisal import appraise
from aequitas.analytics.england_schemes import build_england_schemes


def _build(areas, quality, readiness=None):
    return build_england_schemes(areas, quality, readiness, opening_year=2026)


def _areas():
    return pd.DataFrame({
        "lsoa_cd": ["a", "b", "c"],
        "region": ["North West", "North West", "London"],
        "urban_rural": ["Rural", "Urban", "Urban"],
        "imd_decile": [1, 2, 3],
        "lad_cd": ["x", "y", "z"],
        "population": [100, 200, 300],
        "trips_per_capita": [42, 42, 42],
    })


def _quality():
    return pd.DataFrame({
        "LSOA21CD": ["a", "b", "c"],
        "median_headway_min": [20, 10, 8],
        "evening_isolated": [True, False, False],
        "total_weekday_departures": [60, 120, 150],
    })


def test_ps1_uses_national_median_headway_and_tag_wait_cap_without_inventing_passengers():
    schemes = _build(_areas(), _quality())
    scheme = schemes["E12000002", "all", "bus", "ps1"]
    annual = scheme.forecasts[2026]
    assert annual.frequency_before == 3
    assert annual.frequency_after == 6
    result = appraise("england", "ps1", scheme)
    assert result["hours_saved_per_trip"] == pytest.approx(2 * (7.5 - 5) / 60)
    assert result["additional_trips"] is result["operating_cost"] is result["bcr"] is None


def test_ps2_needs_evening_headway_and_evening_boardings():
    areas = _areas().assign(annual_passenger_journeys=1000)
    schemes = _build(areas, _quality())
    annual = schemes["all", "all", "bus", "ps2"].forecasts[2026]
    assert annual.frequency_before is annual.frequency_after is annual.time_saved_hours is None

    quality = _quality().assign(evening_median_headway_min=[30, 12, 10])
    scheme = _build(areas, quality)["all", "all", "bus", "ps2"]
    assert scheme.forecasts[2026].frequency_before == 2
    assert appraise("england", "ps2", scheme)["additional_trips"] is None


def test_ps1_uses_nts_fallback_and_prefers_observed_trip_length():
    areas = _areas().assign(annual_passenger_journeys=1000, annual_vehicle_km=500)
    scheme = _build(areas, _quality())["all", "all", "bus", "ps1"]
    result = appraise("england", "ps1", scheme)
    assert result["additional_trips"] == pytest.approx(380)
    assert result["operating_cost"] > 0
    assert result["net_tonnes_saved"] is not None  # Published NTS fallback.
    assert result["bcr"] is None

    scheme = _build(areas.assign(observed_trip_km=4), _quality())["all", "all", "bus", "ps1"]
    result = appraise("england", "ps1", scheme)
    assert result["net_tonnes_saved"] == pytest.approx(380 * 4 * (0.30 * 0.17304 - 0.10385) / 1000)


def test_franchise_population_uses_national_top_five_and_intersects_area_filter():
    from aequitas.analytics.england_schemes import franchise_population

    readiness = pd.DataFrame({"lad_cd": ["w", "v", "t", "s", "x", "y"],
                              "franchising_readiness": [20, 19, 18, 17, 16, 15]})
    areas = _areas()
    assert franchise_population(areas, readiness) == 100
    assert franchise_population(areas.loc[areas["lad_cd"] == "y"], readiness) == 0
    assert franchise_population(areas.drop(columns="lad_cd"), readiness) is None


def test_ps1_uses_slower_deprived_cohort_even_when_deprived_median_is_faster():
    quality = _quality().assign(median_headway_min=[32, 8, 20])
    areas = _areas().assign(imd_decile=[1, 1, 2])
    scheme = _build(areas, quality)["all", "all", "bus", "ps1"]
    annual = scheme.forecasts[2026]
    assert annual.frequency_before == 60 / 32
    assert annual.frequency_after == 60 / 20


def test_bus_statistics_join_uses_matching_latest_authorities_and_units():
    from aequitas.analytics.england_schemes import boardings_per_vehicle_km

    boardings = pd.DataFrame({
        "authority_cd": ["x", "x", "y", "z"],
        "year_ending_march": [2025, 2026, 2026, 2026],
        "passenger_journeys": [900, 50, 0, 30],
    })
    mileage = pd.DataFrame({
        "authority_cd": ["x", "x", "y", "z"],
        "year_ending_march": [2025, 2026, 2026, 2026],
        "vehicle_km": [100, 10, 10, 0],
    })

    rates = boardings_per_vehicle_km(boardings, mileage)

    assert rates.dropna().to_dict() == {"x": 5, "y": 0}
    with pytest.raises(ValueError, match="one row"):
        boardings_per_vehicle_km(pd.concat([boardings, boardings.iloc[-1:]]), mileage)


def test_allocated_demand_and_observed_distance_override_supply_only_bods():
    areas = _areas().assign(
        annual_vehicle_km=[500, 111, 222],
        evening_annual_vehicle_km=[100, 0, 0],
        bus_authority_cd=["x", "x", "z"],
        elderly_pct=[30, 0, 0],
        observed_trip_km=[4, None, None],
    )
    quality = _quality().assign(evening_median_headway_min=[30, 12, 10])
    schemes = build_england_schemes(
        areas, quality, opening_year=2026,
        boarding_rates=pd.Series({"x": 2.0, "z": 1.0}, name=2026),
    )

    ps1 = schemes["all", "all", "bus", "ps1"].forecasts[2026]
    ps2 = schemes["all", "all", "bus", "ps2"].forecasts[2026]
    ps3 = schemes["all", "all", "bus", "ps3"].forecasts[2026]
    assert ps1.baseline_passengers == ps3.baseline_passengers == 1000
    assert ps2.baseline_passengers == 200
    assert ps1.bus_trip_km == 4
    assert ps1.removed_car_km == pytest.approx(0.30 * 380 * 4)
    assert ps2.bus_trip_km == pytest.approx(202 / 42 * 1.609344)
    result = appraise("england", "ps2", schemes["all", "all", "bus", "ps2"])
    assert result["additional_trips"] == pytest.approx(200 * (30 / 12 - 1) * 0.38)
    assert result["operating_cost"] > 0
    assert result["bcr"] is None


def test_partial_bus_authority_match_leaves_cohort_journeys_unavailable():
    areas = _areas().assign(imd_decile=[1, 1, 1], annual_vehicle_km=[50, 50, 50])
    quality = _quality().assign(median_headway_min=[50, 40, 30])
    # Both x and y are needed by the rural older cohort, but only x is matched.
    areas = areas.assign(urban_rural=["Rural", "Rural", "Urban"], elderly_pct=[30, 31, 0])
    schemes = build_england_schemes(
        areas, quality, opening_year=2026,
        boarding_rates=pd.Series({"x": 2.0}, name=2026),
    )
    assert schemes["all", "all", "bus", "ps3"].forecasts[2026].baseline_passengers is None
