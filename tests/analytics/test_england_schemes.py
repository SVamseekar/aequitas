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


def test_ps1_uses_national_median_headway_and_tag_wait_below_cap_without_inventing_passengers():
    schemes = _build(_areas(), _quality().assign(median_headway_min=[14, 10, 8]))
    scheme = schemes["E12000002", "all", "bus", "ps1"]
    annual = scheme.forecasts[2026]
    assert annual.frequency_before == 60 / 14
    assert annual.frequency_after == 6
    result = appraise("england", "ps1", scheme)
    assert result["hours_saved_per_trip"] == pytest.approx(2 * (7 - 5) / 60)
    assert result["additional_trips"] is result["operating_cost"] is result["bcr"] is None


def test_frequency_wait_uses_each_sensitivity_weight() -> None:
    areas = _areas().assign(annual_passenger_journeys=1000)
    quality = _quality().assign(median_headway_min=[15, 10, 8])
    scheme = _build(areas, quality)["all", "all", "bus", "ps1"]
    result = appraise("england", "ps1", scheme)

    for case, weight in {"low": 1.5, "central": 2, "high": 2.5}.items():
        outcome = result if case == "central" else result["sensitivity"][case]
        assert outcome["hours_saved_per_trip"] == pytest.approx(weight * 2.5 / 60)
        assert outcome["time_benefit"] == pytest.approx(
            (1000 + outcome["additional_trips"] / 2) * weight * 2.5 / 60 * outcome["vot"],
        )


@pytest.mark.parametrize(
    "km,journeys,expected_bus,expected_car,expected_net",
    [
        (None, None, None, None, None),
        (100, None, 0, None, None),
        (None, 100, None, 0, None),
        (0, 0, 0, 0, 0),
    ],
)
def test_no_frequency_uplift_preserves_missing_activity_baselines(
    km: float | None, journeys: float | None, expected_bus: float | None,
    expected_car: float | None, expected_net: float | None,
) -> None:
    areas = _areas().assign(annual_vehicle_km=km, annual_passenger_journeys=journeys)
    quality = _quality().assign(median_headway_min=10)
    scheme = _build(areas, quality)["all", "all", "bus", "ps1"]
    annual = scheme.forecasts[2026]

    assert annual.frequency_before == annual.frequency_after
    assert annual.additional_vehicle_km == expected_bus
    assert annual.removed_car_km == expected_car
    assert annual.net_tonnes_saved == expected_net
    outcome = appraise("england", "ps1", scheme)
    assert outcome["operating_cost"] == expected_bus
    assert outcome["net_tonnes_saved"] == expected_net


def test_ps2_needs_evening_headway_and_evening_boardings():
    areas = _areas().assign(annual_passenger_journeys=1000)
    schemes = _build(areas, _quality())
    annual = schemes["all", "all", "bus", "ps2"].forecasts[2026]
    assert annual.frequency_before is annual.frequency_after is annual.time_saved_hours is None

    quality = _quality().assign(evening_median_headway_min=[30, 12, 10])
    scheme = _build(areas, quality)["all", "all", "bus", "ps2"]
    assert scheme.forecasts[2026].frequency_before == 2
    assert appraise("england", "ps2", scheme)["additional_trips"] is None


def test_ps1_carbon_requires_observed_distance_and_incremental_bus_vehicle_km():
    from aequitas.warehouse.stats_builders.economic import build_economic_stats

    areas = _areas().assign(annual_passenger_journeys=1000, annual_vehicle_km=500)
    scheme = _build(areas, _quality())["all", "all", "bus", "ps1"]
    result = appraise("england", "ps1", scheme)
    assert result["additional_trips"] == pytest.approx(380)
    assert result["operating_cost"] > 0
    assert result["net_tonnes_saved"] is None
    assert result["bcr"] is None
    carbon = build_economic_stats("j3_carbon", None, "England", scheme=scheme)
    assert carbon["co2_saving_tonnes"] is None
    assert carbon["incremental_bus_vehicle_km"] == pytest.approx(500)
    assert carbon["incremental_bus_co2_tonnes"] == pytest.approx(500 * 1.3199335 / 1000)

    scheme = _build(areas.assign(observed_trip_km=4), _quality())["all", "all", "bus", "ps1"]
    result = appraise("england", "ps1", scheme)
    car_km = 380 * 4 * 0.30 / 1.55
    assert result["net_tonnes_saved"] == pytest.approx((car_km * 0.17304 - 500 * 1.3199335) / 1000)
    assert scheme.forecasts[2026].removed_car_km == pytest.approx(car_km)

    no_bus_km = _build(
        areas.drop(columns="annual_vehicle_km").assign(observed_trip_km=4), _quality(),
    )["all", "all", "bus", "ps1"]
    assert appraise("england", "ps1", no_bus_km)["net_tonnes_saved"] is None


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
        authority_vehicle_km=pd.Series({"x": 1222, "z": 222}),
    )

    ps1 = schemes["all", "all", "bus", "ps1"].forecasts[2026]
    ps2 = schemes["all", "all", "bus", "ps2"].forecasts[2026]
    ps3 = schemes["all", "all", "bus", "ps3"].forecasts[2026]
    assert ps1.baseline_passengers == ps3.baseline_passengers == 2000
    assert ps1.service_km_before == 500
    assert ps2.baseline_passengers == 400
    assert ps1.bus_trip_km == 4
    assert ps1.removed_car_km == pytest.approx(0.30 * 760 * 4 / 1.55)
    assert ps2.bus_trip_km is None
    result = appraise("england", "ps2", schemes["all", "all", "bus", "ps2"])
    assert result["additional_trips"] == pytest.approx(400 * (30 / 12 - 1) * 0.38)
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
        authority_vehicle_km=pd.Series({"x": 100}),
    )
    assert schemes["all", "all", "bus", "ps3"].forecasts[2026].baseline_passengers is None


def test_lta_demand_calibration_conserves_boardings_and_leaves_zero_supply_null() -> None:
    from aequitas.analytics.england_schemes import _allocate_boardings

    areas = _areas().assign(
        bus_authority_cd=["x", "x", "z"], annual_vehicle_km=[10, 30, 0],
        evening_annual_vehicle_km=[5, 3, 0],
    )
    _allocate_boardings(areas, pd.Series({"x": 2, "z": 2}), pd.Series({"x": 100, "z": 500}))
    assert areas["annual_passenger_journeys"].dropna().to_list() == [50, 150]
    assert areas["evening_annual_passenger_journeys"].dropna().to_list() == [25, 15]
    assert pd.isna(areas.at[2, "annual_passenger_journeys"])
    assert pd.isna(areas.at[2, "evening_annual_passenger_journeys"])


def test_drt_benchmark_uses_measurable_demand_cohort_and_reports_missing_areas() -> None:
    areas = _areas().assign(
        urban_rural=["Rural", "Urban", "Rural"], elderly_pct=[30, 20, 31],
        bus_authority_cd=["x", "x", "z"], annual_vehicle_km=[10, 30, 0],
        trip_equivalents=[10, 10, 0],
    )
    schemes = build_england_schemes(
        areas, _quality(), opening_year=2026,
        boarding_rates=pd.Series({"x": 2, "z": 2}), authority_vehicle_km=pd.Series({"x": 100, "z": 500}),
    )
    national = schemes["all", "all", "bus", "ps3"]
    assert national.forecasts[2026].baseline_passengers == 50
    assert "1/2 LSOAs" in national.table_page
    assert schemes["E12000007", "all", "bus", "ps3"].forecasts[2026].baseline_passengers is None


def test_dft_ods_uses_latest_nonoverlapping_authorities_and_raw_units(tmp_path):
    from xml.etree import ElementTree as ET
    from zipfile import ZipFile

    from aequitas.analytics.england_schemes import read_dft_bus_stats

    table_ns = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    office_ns = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"

    def write(filename, sheet, mileage=False):
        root = ET.Element("document")
        table = ET.SubElement(root, table_ns + "table", {table_ns + "name": sheet})
        service = ["Service type [note 3]"] if mileage else []
        dates = ["2025", "2026"]
        header = ["Area code", "Area name", "Included in LTA breakdown?", *service, *dates]
        rows = [
            ("E92000001", "England", "[z]", "Total", 2.0),
            ("E47000017", "Greater Lincolnshire", "Yes [note 8]", "Total", 1.25),
            ("E06000013", "North Lincolnshire", "No [note 8]", "Total", .75),
        ]
        if mileage:
            rows += [("E47000017", "Greater Lincolnshire", "Yes [note 8]", "Commercial", .75)]
        values = [header] + [
            [code, name, flag, *([kind] if mileage else []), .5, value]
            for code, name, flag, kind, value in rows
        ]
        for values_row in values:
            row = ET.SubElement(table, table_ns + "table-row")
            for value in values_row:
                attrs = {office_ns + "value": str(value)} if isinstance(value, float) else {}
                cell = ET.SubElement(row, table_ns + "table-cell", attrs)
                cell.text = "rounded" if attrs else value
        with ZipFile(tmp_path / filename, "w") as archive:
            archive.writestr("content.xml", ET.tostring(root))

    write("bus01.ods", "BUS01e")
    write("bus02_km.ods", "BUS02d_km", mileage=True)
    result = read_dft_bus_stats(tmp_path)
    assert set(result.index) == {"E92000001", "E47000017"}
    assert result.loc["E47000017", "passenger_journeys"] == 1_250_000
    assert result.loc["E47000017", "boardings_per_vehicle_km"] == 1
    assert result["year_ending_march"].eq(2026).all()


def test_lta_lookup_and_validation_use_published_geography():
    from aequitas.analytics.england_schemes import bus_authority_codes, validate_scheduled_km

    official = pd.DataFrame(
        {"vehicle_km": [100, 100, 205], "passenger_journeys": [200, 300, 510],
         "boardings_per_vehicle_km": [2, 3, 510 / 205]},
        index=["E47000017", "E12000007", "E92000001"],
    )
    codes = bus_authority_codes(
        pd.Series(["E06000013", "E07000142", "E09000033", "E06000053"]), official.index,
    )
    assert codes.iloc[:3].to_list() == ["E47000017", "E47000017", "E12000007"]
    assert pd.isna(codes.iloc[3])
    report = validate_scheduled_km(
        pd.DataFrame({"bus_authority_cd": codes, "annual_vehicle_km": [30, 45, 126, 0]}), official,
    )
    assert not report.loc["E47000017", "vehicle_km_flag"]  # Exactly 25% off.
    assert report.loc["E12000007", "vehicle_km_flag"]
    assert report.loc["E92000001", "bods_boardings"] == 528
    assert report.loc["E92000001", "boardings_ratio"] == pytest.approx(528 / 510)


def test_mixed_london_mileage_has_cost_but_above_cap_wait_is_unavailable():
    from aequitas.analytics.appraisal import parameters
    from aequitas.warehouse.stats_builders.economic import build_economic_stats

    areas = _areas().assign(imd_decile=[1, 2, 1], annual_passenger_journeys=[100, 100, 200],
                            annual_vehicle_km=[100, 100, 200])
    quality = _quality().assign(median_headway_min=[40, 25, 35])
    # Add a faster non-target so both London and non-London are above the median.
    areas = pd.concat([areas, areas.iloc[[1]].assign(lsoa_cd="d")], ignore_index=True)
    quality = pd.concat([quality, quality.iloc[[1]].assign(LSOA21CD="d", median_headway_min=20)])
    scheme = _build(areas, quality)["all", "all", "bus", "ps1"]
    result = build_economic_stats("j1_economic_value", None, "England", scheme=scheme)
    profile = parameters("england")
    expected = (200 * profile["london_bus_opex"].value + 100 * profile["opex"].value["outside_london"])
    expected *= (37.5 / 30 - 1) * profile["tax_factor"].value
    expected *= profile["indices"].value["2023"] / profile["indices"].value["2025/26"]
    assert result["baseline_passenger_journeys"] == 300
    assert result["operating_cost"] == pytest.approx(expected)
    assert result["annual_benefit"] is None
    assert "15-minute limit" in result["reason"]
    assert all(case["time_benefit"] is None for case in result["sensitivity"].values())
    assert result["bcr"] is None
