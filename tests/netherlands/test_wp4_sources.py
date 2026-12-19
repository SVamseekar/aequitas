import gzip
import json
from pathlib import Path
from zipfile import ZipFile

import geopandas as gpd
import pandas as pd
import pytest
from shapely import Point, box

from aequitas.netherlands import destinations as dest
from aequitas.netherlands import download as sources


def _areas() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {
            "buurt_code": ["BU00010001", "BU00010002"],
            "gm_code": ["GM0001", "GM0001"],
            "population": [100.0, 0.0],
        },
        geometry=[box(5, 52, 5.1, 52.1), box(5.1, 52, 5.2, 52.1)],
        crs=4326,
    )


def test_signed_wealth_excludes_cbs_sentinels_and_wrong_year(tmp_path: Path) -> None:
    path = tmp_path / "wealth.parquet"
    pd.DataFrame(
        {
            "WijkenEnBuurten": ["BU0363AA01 ", "BU00010002", "BU00010003", "BU0363AA01", "GM0001"],
            "GemiddeldeScore_31": ["-0.25", "-99997", ".", "0.5", "1"],
            "GemiddeldeScore_33": [20, 20, 20, 20, 20],
            "Perioden": ["2023JJ00", "2023JJ00", "2023JJ00", "2022JJ00", "2023JJ00"],
        }
    ).to_parquet(path)
    result = sources.load_wealth(path)
    assert len(result) == 3
    assert result.buurt_code.iloc[0] == "BU0363AA01"
    assert result.wealth_score.iloc[0] == -0.25
    assert result.wealth_score.iloc[1:].isna().all()


def test_source_join_keeps_nulls_and_observed_zero() -> None:
    geography = _areas()
    crime = sources.buurt_values(
        pd.DataFrame(
            {
                "WijkenEnBuurten": [*geography.buurt_code, "BU00020001", "WK000100", "NL00"],
                "TotaalGeregistreerdeMisdrijven_1": ["0", "-1", ".", "200", "500"],
            }
        ),
        {"registered_crimes": ("TotaalGeregistreerdeMisdrijven",)},
    )
    report = {key: {} for key in dest.SOURCE_COLUMNS}
    result = dest.join_wp4(geography, {"d9c": crime}, report)
    assert list(result.buurt_code) == list(geography.buurt_code)
    assert result.loc[0, "crime_per_1k"] == 0
    assert pd.isna(result.loc[1, "registered_crimes"])
    assert result[["long_term_condition_pct", "mean_service_distance_km"]].isna().all().all()
    assert report["d9c"]["buurt_coverage"] == {"registered_crimes": 1}


def test_leefbaarometer_uses_neighbourhood_scores_and_signed_2024_value(tmp_path: Path) -> None:
    archive = tmp_path / "leefbaarometer.zip"
    with ZipFile(archive, "w") as zipped:
        zipped.writestr(
            "release/Leefbaarometer-scores buurten 2002-2024.csv",
            "bu_code,jaar,fys\nBU00010001,2022,0.1\nBU00010001,2024,-0.2\nBU00010002,2024,NA\n",
        )
    frame = dest.join_wp4(
        _areas(),
        {"d9d": sources._read_leefbaarometer(archive)},
        {key: {} for key in dest.SOURCE_COLUMNS},
    )
    assert frame.leefbaarometer_fys.iloc[0] == -0.2
    assert frame.environment_deprivation.iloc[0] == 0.2
    assert pd.isna(frame.environment_deprivation.iloc[1])


def _establishments(first: object, second: object, gemeente: object) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "WijkenEnBuurten": ["BU00010001", "BU00010002", "GM0001    "],
            **{col: [first, second, gemeente] for col in dest.ESTABLISHMENT_COLUMNS.values()},
        }
    )


def test_job_weights_conserve_counts_and_never_reassign_suppressed_buurten() -> None:
    geography = _areas()
    totals = pd.DataFrame({sector: [100.0] for sector in dest.JOB_SECTORS}, index=["GM0001"])
    points = dest.allocate_jobs(geography, _establishments(1, 3, 4), totals)
    assert points.weight.tolist() == [200, 600]
    assert not points.source.str.contains("lower bound").any()
    # The suppressed buurt gets no point and its jobs are not moved to its neighbour.
    points = dest.allocate_jobs(geography, _establishments(1, -99997, 4), totals)
    assert points.area_id.tolist() == ["BU00010001"]
    assert points.weight.tolist() == [200]


def test_suppressed_job_sector_labels_the_weight_as_a_lower_bound() -> None:
    totals = pd.DataFrame({sector: [100.0] for sector in dest.JOB_SECTORS}, index=["GM0001"])
    totals["A"] = float("nan")
    points = dest.allocate_jobs(_areas(), _establishments(1, 3, 4), totals)
    assert points.weight.tolist() == [175, 525]
    assert points.source.str.contains("lower bound").all()


def test_dova_assigns_only_a_single_majority_authority() -> None:
    geography = _areas().assign(gm_code=["GM0001", "GM0002"]).to_crs(28992)
    first, second = geography.geometry
    zones = gpd.GeoDataFrame(
        {"concessieverlener": ["provincie A", "provincie B", "provincie C"]},
        geometry=[first, second, second],
        crs=28992,
    )
    result = sources.assign_authorities(geography, zones)
    assert result.gm_code.tolist() == ["GM0001"]
    assert result.concessieverlener.tolist() == ["provincie A"]


def test_dova_zones_skip_rail_and_ended_concessions(tmp_path: Path) -> None:
    authorities = tmp_path / "authorities.xml.gz"
    networks = tmp_path / "networks.xml.gz"
    with gzip.open(authorities, "wt") as stream:
        stream.write(
            '<r><members><Authority id="a"><Name>provincie A</Name>'
            "<ShortName>PA</ShortName></Authority></members></r>"
        )
    ring = "<exterior><LinearRing><posList>0 0 1 0 1 1 0 0</posList></LinearRing></exterior>"
    body = ""
    for code, end in (("BUS", ""), ("RAIL-X", ""), ("OLD", "<ToDate>2020-01-01</ToDate>")):
        body += (
            f"<Network><ShortName>{code}</ShortName><ValidBetween>{end}</ValidBetween>"
            '<AuthorityRef ref="a"/></Network>'
            f"<TransportAdministrativeZone><ShortName>{code}</ShortName>"
            f"<Polygon>{ring}</Polygon></TransportAdministrativeZone>"
        )
    with gzip.open(networks, "wt") as stream:
        stream.write(f"<r><members>{body}</members></r>")
    zones = sources.dova_bus_zones(networks, authorities, "2026-11-20")
    assert zones.concession.tolist() == ["BUS"]
    assert zones.concessieverlener.tolist() == ["provincie A"]


def test_duo_reads_the_comma_separated_register(tmp_path: Path) -> None:
    path = tmp_path / "vestigingenbo.csv"
    path.write_text(
        '"INSTELLINGSCODE","VESTIGINGSCODE","VESTIGINGSNAAM","STRAATNAAM",'
        '"HUISNUMMER-TOEVOEGING","POSTCODE"\n"32JK","32JK00","School","Melkweg","3-A","9306TC"\n'
    )
    frame = dest._read_duo(path, "bo")
    assert frame.dest_id.tolist() == ["duo-bo-32JK00"]
    assert frame.number.tolist() == ["3-A"]


def test_points_use_polygon_membership_and_avoid_labeling_generic_doctors_as_gp() -> None:
    points = gpd.GeoDataFrame(
        {
            "dest_id": ["inside", "outside"],
            "dest_type": ["gp", "gp"],
            "name": ["A", "B"],
            "source": ["fixture", "fixture"],
        },
        geometry=[Point(5.01, 52.01), Point(5.01, 51.99)],
        crs=4326,
    )
    assert dest.in_country_points(points, _areas()).dest_id.tolist() == ["inside"]
    assert dest._osm_kind({"amenity": "doctors"}) is None
    assert dest._osm_kind({"healthcare:speciality": "general_practice;geriatrics"}) == "gp"


def test_download_receipt_gates_rows_and_hashes_bytes(tmp_path: Path) -> None:
    path = tmp_path / "snapshot.csv"
    path.write_bytes(b"code,value\n1,2\n")
    with pytest.raises(ValueError, match="expected at least 2"):
        sources.file_receipt(path, "https://example.test", 1, 2)
    receipt = sources.file_receipt(path, "https://example.test", 1, 1)
    assert receipt["url"] == "https://example.test"
    assert len(receipt["sha256"]) == 64
    assert receipt["rows"] == 1
    assert len(receipt["date"]) == 10


def test_statline_rejects_a_truncated_final_page(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        url = "https://example.test/statline"
        content = b'{"odata.count":"2","value":[{"ID":1}]}'

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return json.loads(self.content)

    monkeypatch.setattr(sources.requests.Session, "get", lambda *args, **kwargs: Response())
    with pytest.raises(ValueError, match="Incomplete StatLine extract: 1 of 2"):
        sources._statline_rows(Response.url, {})


def _snapshot(raw: Path, name: str, frame: pd.DataFrame) -> None:
    """Write a StatLine snapshot and its receipt exactly as wp4_statline does."""
    path = raw / "netherlands" / "wp4" / f"{name}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)
    receipt = sources.file_receipt(path, "https://example.test/" + name, len(frame), 1)
    path.with_suffix(".json").write_text(json.dumps(receipt), encoding="utf-8")


def _no_minimum(monkeypatch: pytest.MonkeyPatch) -> None:
    real = sources.wp4_statline

    def small(raw, name, url, params, minimum, *, download, transform=None):  # noqa: ANN001, ANN202
        return real(raw, name, url, params, 1, download=download, transform=transform)

    monkeypatch.setattr(sources, "wp4_statline", small)


def test_crime_loader_reads_latest_year_total_per_buurt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_minimum(monkeypatch)
    year = sources.CRIME_YEAR
    _snapshot(
        tmp_path,
        f"crime_47018NED_{year}",
        pd.DataFrame(
            {
                "ID": [1, 2, 3, 4],
                "SoortMisdrijf": ["0.0.0 "] * 4,
                "WijkenEnBuurten": ["NL00      ", "BU00010001", "BU00010002", "BU00010003"],
                "Perioden": [f"{year}JJ00"] * 3 + ["2024JJ00"],
                "GeregistreerdeMisdrijven_1": [9, 0, None, 7],
            }
        ),
    )
    frame, receipt = sources.download_crime_47018ned(tmp_path, download=False)
    assert frame.buurt_code.tolist() == ["BU00010001", "BU00010002"]
    assert frame.registered_crimes.iloc[0] == 0
    assert pd.isna(frame.registered_crimes.iloc[1])
    assert receipt["period"] == year
    assert receipt["size_bytes"] > 0


def test_health_loader_keeps_adults_and_published_measures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_minimum(monkeypatch)
    table, year = sources.HEALTH_TABLE, sources.HEALTH_YEAR
    _snapshot(
        tmp_path,
        f"health_{table}_{year}",
        pd.DataFrame(
            {
                "ID": [1, 2, 3],
                "Leeftijd": ["20300", "80200", "20300"],
                "Marges": ["MW00000"] * 3,
                "WijkenEnBuurten": ["BU00010001", "BU00010001", "BU00010002"],
                "Perioden": [f"{year}JJ00"] * 3,
                "ErvarenGezondheidGoedZeerGoed_4": [70.0, 50.0, None],
                "EenOfMeerLangdurigeAandoeningen_16": [30.0, 60.0, -99997.0],
            }
        ),
    )
    _snapshot(
        tmp_path,
        f"health_{table}_age_codes",
        pd.DataFrame(
            {"Key": ["20300", "80200"], "Title": ["18 jaar of ouder", "65 jaar of ouder"]}
        ),
    )
    frame, receipt = sources.download_rivm_health(tmp_path, download=False)
    assert frame.buurt_code.tolist() == ["BU00010001", "BU00010002"]
    assert frame.good_health_pct.iloc[0] == 70.0
    assert frame.long_term_condition_pct.iloc[0] == 30.0
    assert frame.iloc[1, 1:].isna().all()
    assert receipt["age_dimension"]["rows"] == 2


def test_nabijheid_loader_uses_primary_school_distance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_minimum(monkeypatch)
    _snapshot(
        tmp_path,
        "nabijheid_86134NED_2024",
        pd.DataFrame(
            {
                "ID": [0, 1],
                "WijkenEnBuurten": ["GM0001    ", "BU00010001"],
                "AfstandTotHuisartsenpraktijk_5": [1.0, 0.4],
                "AfstandTotGroteSupermarkt_24": [1.0, 0.6],
                "AfstandTotSchool_60": [1.0, 0.8],
                "AfstandTotSchool_64": [2.0, 3.5],
            }
        ),
    )
    frame, _ = sources.download_nabijheid_86134ned(tmp_path, download=False)
    assert frame.to_dict("records") == [
        {"buurt_code": "BU00010001", "km_gp": 0.4, "km_supermarket": 0.6, "km_school": 0.8}
    ]


def test_statline_snapshot_must_match_its_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_minimum(monkeypatch)
    _snapshot(tmp_path, "nabijheid_86134NED_2024", pd.DataFrame({"ID": [1]}))
    path = tmp_path / "netherlands/wp4/nabijheid_86134NED_2024.parquet"
    pd.DataFrame({"ID": [2]}).to_parquet(path, index=False)
    with pytest.raises(ValueError, match="does not match its receipt"):
        sources.download_nabijheid_86134ned(tmp_path, download=False)


def test_statline_download_always_refreshes_and_records_table_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _snapshot(tmp_path, "t", pd.DataFrame({"ID": [1]}))
    fresh = pd.DataFrame({"ID": [1, 2]})
    monkeypatch.setattr(sources, "_statline_rows", lambda url, params: (fresh, url, "f" * 64))
    info = {"table": "T", "modified": "2026-11-16T02:00:00", "period": "2025"}
    monkeypatch.setattr(sources, "statline_table_info", lambda url: info)
    frame, receipt = sources.wp4_statline(tmp_path, "t", "https://x.test", {}, 1, download=True)
    assert len(frame) == 2
    assert receipt["source_table"]["modified"] == "2026-11-16T02:00:00"
    assert {"url", "date", "sha256", "size_bytes", "retrieved_at"} <= receipt.keys()
    saved = json.loads((tmp_path / "netherlands/wp4/t.json").read_text(encoding="utf-8"))
    assert saved["rows"] == 2


def test_statline_table_info_reads_publisher_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    class Response:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {
                "value": [
                    {
                        "Identifier": "47018NED",
                        "Title": "Geregistreerde misdrijven",
                        "Period": "2012-2025",
                        "Modified": "2026-11-16T02:00:00",
                        "ReasonDelivery": "Herontwerp",
                    }
                ]
            }

    def get(url: str, **kwargs: object) -> Response:
        calls.append(url)
        return Response()

    monkeypatch.setattr(sources.requests, "get", get)
    info = sources.statline_table_info(sources.CRIME_URL)
    assert calls == ["https://dataderden.cbs.nl/ODataFeed/odata/47018NED/TableInfos"]
    assert info["period"] == "2012-2025"
    with pytest.raises(ValueError, match="Not a StatLine"):
        sources.statline_table_info("https://example.test/file.csv")


class _Download:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.url = "https://example.test/final.csv"
        self.headers = {"Last-Modified": "Thu, 05 Nov 2026 14:43:04 GMT"}

    def __enter__(self) -> "_Download":
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def raise_for_status(self) -> None:
        pass

    def iter_content(self, size: int) -> list[bytes]:
        return [self.body]


def _lines(path: Path) -> list[str]:
    return path.read_text().splitlines()


def test_file_download_refreshes_an_existing_copy_with_a_full_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "source.csv"
    path.write_text("old\n")
    monkeypatch.setattr(sources.requests, "get", lambda *a, **k: _Download(b"a\nb\n"))
    rows, receipt = sources.wp4_file(path, "https://example.test", _lines, 2, download=True)
    assert rows == ["a", "b"]
    assert path.read_bytes() == b"a\nb\n"
    assert receipt["url"] == "https://example.test/final.csv"
    assert receipt["size_bytes"] == 4
    assert receipt["source_last_modified"].startswith("Thu, 05 Nov 2026")
    saved = json.loads((tmp_path / "source.csv.wp4.json").read_text(encoding="utf-8"))
    assert saved["sha256"] == receipt["sha256"]
    # Offline reads check the bytes against the receipt.
    assert sources.wp4_file(path, "u", _lines, 2, download=False)[1] == saved
    path.write_text("x\ny\n")
    with pytest.raises(ValueError, match="do not match"):
        sources.wp4_file(path, "u", _lines, 2, download=False)


def test_file_download_keeps_the_old_copy_when_the_new_one_fails_its_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "source.csv"
    path.write_text("old\nrows\n")
    monkeypatch.setattr(sources.requests, "get", lambda *a, **k: _Download(b"one\n"))
    with pytest.raises(ValueError, match="expected at least 2"):
        sources.wp4_file(path, "https://example.test", _lines, 2, download=True)
    assert path.read_text() == "old\nrows\n"


def test_dova_index_lists_the_dated_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    html = (
        '<a href="NeTEx_DOVA_authorities_2026-11-20.xml.gz">a</a>'
        '<a href="NeTEx_DOVA_networks_2026-11-20.xml.gz">n</a>'
        '<a href="NeTEx_DOVA_networks_2026-10-01.xml.gz">old</a>'
    )
    fetched = []

    def fake_file(path, url, read, minimum, *, download):  # noqa: ANN001, ANN202
        fetched.append(url)
        if path.name.endswith(".html"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(html)
            return read(path), {"url": url}
        return [], {"url": url}

    monkeypatch.setattr(sources, "wp4_file", fake_file)
    report: dict = {}
    sources.download_dova_register(tmp_path, download=True, report=report)
    assert fetched[1:] == [
        sources.DOVA_NETEX_URL + "NeTEx_DOVA_authorities_2026-11-20.xml.gz",
        sources.DOVA_NETEX_URL + "NeTEx_DOVA_networks_2026-11-20.xml.gz",
    ]


def test_hospital_register_reads_every_vzinfo_site(tmp_path: Path) -> None:
    path = tmp_path / "hospitals.xlsx"
    with pd.ExcelWriter(path) as writer:
        pd.DataFrame({"Toelichting": ["Peildatum: maart 2026"]}).to_excel(
            writer, sheet_name="Toelichting", index=False
        )
        pd.DataFrame(
            {
                "Locnr": ["101804", "100307"],
                "Naam": ["Ziekenhuis Goes", "Polikliniek"],
                "Straat": ["'s-Gravenpolderseweg", "A. Schweitzerplaats"],
                "Nummer": ["114", "8"],
                "Postcode": ["4462 RA", "3318 AS"],
                "Type": ["Algemeen ziekenhuis", "Buitenpolikliniek"],
            }
        ).to_excel(writer, sheet_name="Ziekenhuislocaties 2026", index=False)
    frame = dest._read_hospitals(path)
    assert frame.dest_id.tolist() == ["vzinfo-101804", "vzinfo-100307"]
    assert frame.site_type.tolist() == ["Algemeen ziekenhuis", "Buitenpolikliniek"]
    assert dest._address_key(*frame.iloc[0][["street", "number", "postcode"]]) == (
        "'s-gravenpolderseweg",
        "114",
        "4462RA",
    )


def test_municipal_jobs_sum_split_sectors_and_scale_thousands() -> None:
    sectors = {"A": "301000", "B-F": "300003", "G": "354200", "H": "383100", "I": "389100"}
    sectors |= {"J": "391600", "K": "396300", "L": "402000", "M-N": "300010"}
    sectors |= {"O-Q": "300012", "R-U": "300014"}
    dimension = pd.DataFrame(
        {
            "Key": [*sectors.values(), "T001081"],
            "Title": [f"{s} Sector" for s in sectors] + ["A-U Alle economische activiteiten"],
        }
    )
    frame = pd.DataFrame(
        {
            "RegioS": ["GM0001"] * len(sectors) + ["PV20"],
            "Perioden": ["2025JJ00"] * (len(sectors) + 1),
            "BedrijfstakkenBranchesSBI2008": [*sectors.values(), "301000"],
            "BanenVanWerknemersInDecember_1": [1.5] * len(sectors) + [99.0],
        }
    )
    jobs = dest._municipal_jobs(frame, dimension)
    assert jobs.index.tolist() == ["GM0001"]
    assert jobs.loc["GM0001", "A"] == 1_500
    assert jobs.loc["GM0001", "G+I"] == 3_000


def test_geocoding_retries_refusals_and_gives_each_unmatched_site_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusals = {"count": 0}

    def fake_points(address, raw, *, download):  # noqa: ANN001, ANN202
        postcode = address[2]
        if postcode == "1111AA" and refusals["count"] < 2:
            refusals["count"] += 1
            raise dest.requests.ConnectionError("Connection refused")
        receipt = {"url": postcode, "date": "2026-12-08", "sha256": "0" * 64, "rows": 1}
        points = {"1111AA": Point(5.01, 52.01), "4444AA": Point(9.0, 40.0)}
        matches = {"2222AA": 0, "5555AA": 2}.get(postcode, 1)
        return points.get(postcode), {**receipt, "bag_matches": matches}

    monkeypatch.setattr(dest, "_pdok_points", fake_points)
    monkeypatch.setattr(dest, "PDOK_BACKOFF_S", 0)
    register = pd.DataFrame(
        {
            "dest_id": ["ok", "none", "bad", "abroad", "many"],
            "name": ["A", "B", "C", "D", "E"],
            "street": ["Straat"] * 5,
            "number": ["1", "2", "", "4", "5"],
            "postcode": ["1111 AA", "2222AA", "3333AA", "4444AA", "5555AA"],
        }
    )
    points, summary = dest.geocode_register(
        register, "school", "fixture", tmp_path, _areas(), download=True
    )
    assert points.dest_id.tolist() == ["ok"]
    assert refusals["count"] == 2
    assert summary["failed_queries"] == 0
    reasons = summary["unmatched_ids"]
    assert reasons["none"].startswith("no BAG address")
    assert reasons["bad"].startswith("register address lacks")
    assert reasons["abroad"] == "point lies outside the CBS land buurten"
    assert reasons["many"].startswith("several BAG points")
    assert sum(summary["unmatched_reasons"].values()) == summary["unmatched"] == 4


def test_pdok_requires_exact_postcode_house_number_and_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_file(*args: object, **kwargs: object) -> tuple[list[dict], dict]:
        return [
            {
                "straatnaam": "Voorbeeldstraat",
                "huisnummer": 5,
                "postcode": "1234AB",
                "centroide_ll": "POINT(5 52)",
            },
            {
                "straatnaam": "Voorbeeldstraat",
                "huisnummer": 5,
                "postcode": "1234AA",
                "huisletter": "B",
                "centroide_ll": "POINT(5.1 52.1)",
            },
        ], {}

    monkeypatch.setattr(dest, "wp4_file", fake_file)
    # An abbreviated street name still resolves through the BAG address key.
    correct, _ = dest._pdok_points(("voorbeeldstr", "5B", "1234AA"), tmp_path, download=True)
    incomplete, _ = dest._pdok_points(("voorbeeldstraat", "5", "1234AA"), tmp_path, download=True)
    assert correct == Point(5.1, 52.1)
    assert incomplete is None


def test_statline_keeps_the_last_good_snapshot_when_the_new_extract_fails_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = pd.DataFrame({"ID": [1], "WijkenEnBuurten": ["BU00000001"]})
    _snapshot(tmp_path, f"crime_47018NED_{sources.CRIME_YEAR}", good)
    path = tmp_path / "netherlands/wp4" / f"crime_47018NED_{sources.CRIME_YEAR}.parquet"
    before = path.read_bytes()
    # A large but unusable extract: the period and measure columns are missing.
    broken = pd.DataFrame({"ID": [1, 2], "WijkenEnBuurten": ["BU00000001", "BU00000002"]})
    monkeypatch.setattr(sources, "_statline_rows", lambda url, params: (broken, url, "f" * 64))
    monkeypatch.setattr(sources, "statline_table_info", lambda url: {"table": "47018NED"})
    _no_minimum(monkeypatch)
    with pytest.raises((KeyError, ValueError)):
        sources.download_crime_47018ned(tmp_path, download=True)
    assert path.read_bytes() == before


def test_unreconcilable_sector_is_not_shared_over_published_buurten() -> None:
    geography = gpd.GeoDataFrame(
        {
            "buurt_code": ["BU00010001", "BU00010002", "BU00010003"],
            "gm_code": ["GM0001"] * 3,
            "population": [1.0, 1.0, 1.0],
        },
        geometry=[box(5, 52, 5.1, 52.1), box(5.1, 52, 5.2, 52.1), box(5.2, 52, 5.3, 52.1)],
        crs=4326,
    )
    establishments = pd.DataFrame(
        {
            "WijkenEnBuurten": ["BU00010001", "BU00010002", "BU00010003", "GM0001    "],
            **{col: [3, 2, -99997, 4] for col in dest.ESTABLISHMENT_COLUMNS.values()},
        }
    )
    totals = pd.DataFrame({sector: [100.0] for sector in dest.JOB_SECTORS}, index=["GM0001"])
    points = dest.allocate_jobs(geography, establishments, totals)
    # 3 + 2 published exceed the gemeente's 4 while a buurt is suppressed: the suppressed
    # buurt's share is unknown, so no buurt receives the sector's jobs.
    assert points.empty
    unreconciled = points.attrs["unreconciled_sectors"]
    assert {row["gm_code"] for row in unreconciled} == {"GM0001"}
    assert {row["sector"] for row in unreconciled} == set(dest.ESTABLISHMENT_COLUMNS)
    assert all("exceed" in row["reason"] for row in unreconciled)


def test_source_join_gives_every_null_a_field_level_reason() -> None:
    geography = _areas()
    crime = sources.buurt_values(
        pd.DataFrame(
            {
                "WijkenEnBuurten": ["BU00010001"],
                "TotaalGeregistreerdeMisdrijven_1": ["-1"],
            }
        ),
        {"registered_crimes": ("TotaalGeregistreerdeMisdrijven",)},
    )
    report = {key: {} for key in dest.SOURCE_COLUMNS}
    result = dest.join_wp4(geography, {"d9c": crime}, report)
    reasons = result.set_index("buurt_code")["registered_crimes_reason"]
    assert reasons["BU00010001"] == dest.SUPPRESSED_BY_SOURCE
    assert reasons["BU00010002"] == dest.ABSENT_FROM_SOURCE
    assert result["good_health_pct_reason"].eq(dest.SOURCE_UNAVAILABLE).all()
    derived = ("crime_per_1k", "environment_deprivation", "mean_service_distance_km")
    for column in (*(c for cols in dest.SOURCE_COLUMNS.values() for c in cols), *derived):
        assert (result[column].isna() == result[f"{column}_reason"].notna()).all(), column


def test_failed_health_refresh_keeps_both_health_and_age_snapshots_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_minimum(monkeypatch)
    table, year = sources.HEALTH_TABLE, sources.HEALTH_YEAR
    good = pd.DataFrame(
        {
            "ID": [1, 2],
            "Leeftijd": ["20300", "20300"],
            "Marges": ["MW00000"] * 2,
            "WijkenEnBuurten": ["BU00010001", "BU00010002"],
            "Perioden": [f"{year}JJ00"] * 2,
            "ErvarenGezondheidGoedZeerGoed_4": [70.0, 60.0],
            "EenOfMeerLangdurigeAandoeningen_16": [30.0, 40.0],
        }
    )
    _snapshot(tmp_path, f"health_{table}_{year}", good)
    _snapshot(
        tmp_path,
        f"health_{table}_age_codes",
        pd.DataFrame({"Key": ["20300"], "Title": ["18 jaar of ouder"]}),
    )
    fresh_ages = pd.DataFrame({"Key": ["99999"], "Title": ["18 jaar of ouder"]})
    broken = good.drop(columns=["ErvarenGezondheidGoedZeerGoed_4"]).assign(Leeftijd="99999")

    def rows(url: str, params: dict) -> tuple[pd.DataFrame, str, str]:
        return (broken if params else fresh_ages), url, "f" * 64

    monkeypatch.setattr(sources, "_statline_rows", rows)
    monkeypatch.setattr(sources, "statline_table_info", lambda url: {"table": table})
    with pytest.raises((KeyError, ValueError)):
        sources.download_rivm_health(tmp_path, download=True)
    frame, _ = sources.download_rivm_health(tmp_path, download=False)
    assert frame.good_health_pct.tolist() == [70.0, 60.0]


def test_crime_rate_reason_separates_no_residents_from_unpublished_population() -> None:
    geography = _areas().assign(population=[0.0, float("nan")])
    crime = pd.DataFrame(
        {"buurt_code": ["BU00010001", "BU00010002"], "registered_crimes": [5.0, 7.0]}
    )
    report = {key: {} for key in dest.SOURCE_COLUMNS}
    result = dest.join_wp4(geography, {"d9c": crime}, report).set_index("buurt_code")
    assert result.loc["BU00010001", "crime_per_1k_reason"] == dest.NO_POPULATION
    assert result.loc["BU00010002", "crime_per_1k_reason"] == dest.POPULATION_UNPUBLISHED
