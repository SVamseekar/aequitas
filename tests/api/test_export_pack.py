"""Research pack CSV schema — English headers, score + caveats."""

import csv
import io
import shutil
import subprocess

import duckdb
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from aequitas.api.services.export_pack import CAVEATS, pack_csv, pack_payload

try:
    import aequitas.ireland  # noqa: F401

    _HAS_IRELAND = True
except ImportError:
    _HAS_IRELAND = False


def test_pack_csv_english_headers_and_caveats() -> None:
    payload = pack_payload(None, region="all", urban_rural="all")
    text = pack_csv(payload)
    assert text.startswith("Section,Item,Value")
    assert "In-country score" in text
    assert "Research pack, not a statutory BSIP submission." in text
    assert "Not TfL PTAL" in text
    assert "Official BSIP 2024 submission" not in text
    for c in CAVEATS:
        assert c in text


def _pin(client: TestClient, scope: dict[str, str]) -> dict[str, str]:
    preview = client.get("/api/export/pack.json", params=scope)
    assert preview.status_code == 200
    return {**scope, "snapshot_id": preview.json()["snapshot_id"]}


def test_pack_endpoint_csv(api_client: TestClient) -> None:
    scope = {"region": "all", "urban_rural": "all"}
    resp = api_client.get("/api/export/pack.csv", params=_pin(api_client, scope))
    assert resp.status_code == 200
    assert "text/csv" in resp.headers.get("content-type", "")
    body = resp.text
    assert "Section,Item,Value" in body
    assert "Caveat" in body


def test_pack_endpoint_html(api_client: TestClient) -> None:
    scope = {"region": "E12000005", "urban_rural": "rural"}
    resp = api_client.get("/api/export/pack.html", params=_pin(api_client, scope))
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert "statutory BSIP" in resp.text
    assert "Aequitas research briefing pack" in resp.text


@pytest.mark.parametrize("extension", ["json", "csv", "html", "pdf"])
def test_research_pack_rejects_all_mode_scope(api_client: TestClient, extension: str) -> None:
    response = api_client.get(f"/api/export/pack.{extension}", params={"mode": "all"})
    assert response.status_code == 400
    assert "all-mode" in response.json()["detail"]


@pytest.mark.skipif(not _HAS_IRELAND, reason="Ireland pack not on this branch")
def test_ireland_pack_csv_names_tfi_not_england() -> None:
    payload = pack_payload(None, region="all", urban_rural="all", country="ireland")
    body = pack_csv(payload)
    assert "BODS" not in body
    assert "England" not in body
    assert "TFI" in body
    assert "Small Areas" in body
    assert "Pobal HP" in body
    assert "Republic" in body


@pytest.mark.skipif(not _HAS_IRELAND, reason="Ireland pack not on this branch")
def test_ireland_pack_html_names_tfi_not_england() -> None:
    from aequitas.api.services.export_pack import pack_html

    payload = pack_payload(None, region="all", urban_rural="all", country="ireland")
    body = pack_html(payload)
    assert "BODS" not in body
    assert "England" not in body
    assert "TFI" in body or "Republic" in body
    assert "Pobal HP" in body or "Small Areas" in body


@pytest.mark.parametrize(
    "country,status,median,note",
    [
        ("england", "available", 0, None),
        ("ireland", "partial", 12.5, "Travel counts are unavailable for 1 matching origin."),
        ("netherlands", "missing_data", None, "Destination counts were not stored."),
        ("france", "mixed_snapshot", None, "Regional checkpoints use different inputs."),
    ],
)
def test_pack_formats_preserve_reach_evidence(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    country: str,
    status: str,
    median: float | None,
    note: str | None,
) -> None:
    from aequitas.api.services import reach_query

    frame = pd.DataFrame()
    if median is None:
        frame.attrs.update(reach_status=status, reach_reason=note)
    else:
        values = [0, 0] if median == 0 else [12, 13, None]
        frame = pd.DataFrame(
            {
                "lsoa": [f"origin-{i}" for i in range(len(values))],
                "dest_type": "gp",
                "t_30": values,
            }
        )
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **scope: frame)
    scope = {"country": country, "dest_type": "gp", "cutoff": 30, "pack": "current"}
    direct = api_client.get("/api/reach", params=scope).json()
    preview = api_client.get("/api/export/pack.json", params=scope)
    assert preview.status_code == 200
    assert preview.json()["reach"] == direct
    assert preview.json()["filter"]["country"] == country
    assert (direct["status"], direct["median"], direct["note"]) == (status, median, note)

    scope["snapshot_id"] = preview.json()["snapshot_id"]
    response = api_client.get("/api/export/pack.csv", params=scope)
    rows = {
        item: value
        for section, item, value in csv.reader(io.StringIO(response.text))
        if section == "Reach"
    }
    assert rows["Status"] == status
    assert rows["Available"] == str(median is not None)
    assert rows["Median destinations"] == ("" if median is None else str(float(median)))
    assert rows["Covered origins"] == ("" if median is None else "2")
    assert rows.get("Note") == note

    expected = "Unavailable" if median is None else f"{median:g}"
    count = "Unavailable" if median is None else str(direct["n_areas"])
    html = api_client.get("/api/export/pack.html", params=scope).text
    assert status.replace("_", " ") in html.lower()
    assert f'<th scope="row">Median destinations</th><td>{expected}</td>' in html
    assert f'<th scope="row">Covered origins</th><td>{count}</td>' in html
    pdf = api_client.get("/api/export/pack.pdf", params=scope)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    converter = shutil.which("pdftotext")
    if converter is None:
        pytest.skip("pdftotext is needed to inspect PDF values")
    report = " ".join(
        subprocess.check_output(
            [converter, "-layout", "-", "-"],
            input=pdf.content,
        )
        .decode()
        .split()
    )
    assert status.replace("_", " ") in report.lower()
    assert f"Median destinations {expected}" in report
    assert f"Covered origins {count}" in report
    if note:
        assert note in html and note in report


def test_bands_london_rural_empty(api_client: TestClient) -> None:
    resp = api_client.get("/api/reach/bands?region=E12000007&urban_rural=rural")
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("empty") is True
    assert "London" in (body.get("empty_reason") or "")


def test_studio_pack_preview_and_all_formats_use_the_same_run(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aequitas.api.auth.dependencies import _DEV_TENANT_ID, _DEV_USER_ID
    from aequitas.api.routers import studio

    scope = {"country": "ireland", "region": "dublin", "urban_rural": "urban"}
    monkeypatch.setitem(
        studio._JOBS,
        "fixture",
        {
            "id": "fixture",
            "user_id": _DEV_USER_ID,
            "tenant_id": _DEV_TENANT_ID,
            "status": "done",
            "patch": scope,
            "result": {
                "ok": True,
                "mode": "walk_to_stop",
                "people_gained": 0,
                "note": "Stored run note",
                "n_areas": 1,
                "areas": [{"area": "a"}],
            },
        },
    )
    params = {**scope, "studio_job": "fixture"}
    preview = api_client.get("/api/export/pack.json", params=params)
    assert preview.status_code == 200
    assert preview.json()["studio"]["people_gained"] == 0
    params["snapshot_id"] = preview.json()["snapshot_id"]
    for extension in ("csv", "html", "pdf"):
        response = api_client.get(f"/api/export/pack.{extension}", params=params)
        assert response.status_code == 200
        if extension == "pdf":
            assert response.content.startswith(b"%PDF")
            if converter := shutil.which("pdftotext"):
                body = subprocess.check_output(
                    [converter, "-", "-"], input=response.content
                ).decode()
                assert "Stored run note" in body
                assert "Score before reason" in body
        else:
            assert "Stored run note" in response.text
            assert "Score before reason" in response.text
    for extension in ("json", "csv", "html", "pdf"):
        response = api_client.get(
            f"/api/export/pack.{extension}", params={**params, "region": "cork"}
        )
        assert response.status_code == 400
    studio._JOBS["fixture"]["result"].update(ok=False, n_areas=0, areas=[])
    assert api_client.get("/api/export/pack.csv", params=params).status_code == 404


def test_download_rejects_a_reach_cache_changed_after_preview(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aequitas.api.services import reach_query

    frame = pd.DataFrame({"lsoa": ["a"], "dest_type": ["jobs"], "t_45": [12]})
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **kwargs: frame)
    scope = {"pack": "current"}
    preview = api_client.get("/api/export/pack.json", params=scope).json()
    assert preview["reach"]["median"] == 12
    download_scope = {**scope, "snapshot_id": preview.get("snapshot_id", "0" * 64)}
    frame["t_45"] = 42
    for extension in ("csv", "html", "pdf"):
        stale = api_client.get(f"/api/export/pack.{extension}", params=download_scope)
        assert stale.status_code == 409, (extension, stale.status_code)
        assert stale.json()["detail"]["code"] == "research_snapshot_changed"
        assert api_client.get(f"/api/export/pack.{extension}", params=scope).status_code == 422
    assert (
        preview["snapshot_id"]
        != api_client.get("/api/export/pack.json", params=scope).json()["snapshot_id"]
    )


def test_studio_pack_and_job_reads_require_the_same_owner_and_tenant(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from aequitas.api.auth import db
    from aequitas.api.auth.sessions import COOKIE_NAME, sign_session_id
    from aequitas.api.routers import studio

    session = {
        "id": "test-session",
        "tenant_id": "owner-tenant",
        "user_id": "owner",
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    monkeypatch.setattr(db, "get_pool", AsyncMock())
    monkeypatch.setattr(db, "get_session", AsyncMock(return_value=session))
    monkeypatch.setattr(db, "get_membership", AsyncMock(return_value={"role": "member"}))
    api_client.cookies.set(COOKIE_NAME, sign_session_id(session["id"]))
    monkeypatch.setattr(studio, "_run_job", lambda *args: None)
    scope = {"country": "england", "region": "all", "urban_rural": "all"}
    created = api_client.post(
        "/api/studio/jobs",
        json={
            **scope,
            "ops": [{"op": "add_stop", "lat": 52.48, "lon": -1.9}],
        },
    )
    assert created.status_code == 200
    job_id = created.json()["id"]
    monkeypatch.setitem(studio._JOBS[job_id], "status", "done")
    monkeypatch.setitem(
        studio._JOBS[job_id],
        "result",
        {
            "ok": True,
            "mode": "walk_to_stop",
            "people_gained": 12,
            "n_areas": 1,
            "areas": [{"area": "private"}],
        },
    )
    params = {**scope, "studio_job": job_id}
    owner = api_client.get("/api/export/pack.json", params=params)
    assert owner.status_code == 200
    assert owner.json()["studio"]["people_gained"] == 12
    pinned = {**params, "snapshot_id": owner.json().get("snapshot_id", "0" * 64)}
    read = f"/api/studio/jobs/{job_id}"
    for user, tenant in [("owner", "another-tenant"), ("another-user", "owner-tenant")]:
        session.update(user_id=user, tenant_id=tenant)
        for extension in ("json", "csv", "html", "pdf"):
            denied = api_client.get(f"/api/export/pack.{extension}", params=pinned)
            assert denied.status_code == 404, (extension, denied.status_code)
            assert denied.json() == api_client.get(read).json()
        for path in (read, f"{read}/result", f"{read}/winners.csv"):
            assert api_client.get(path).status_code == 404
    session.update(user_id="owner", tenant_id="owner-tenant")
    assert api_client.get(f"{read}/result").json()["people_gained"] == 12
    assert api_client.get("/api/export/pack.csv", params=pinned).status_code == 200


def test_pdf_and_html_values_match_the_preview(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aequitas.api.services import reach_query

    frame = pd.DataFrame(
        {
            "lsoa": ["a", "b", "c"],
            "dest_type": ["jobs"] * 3,
            "t_45": [121, 123, 125],
        }
    )
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **kwargs: frame)
    preview = api_client.get("/api/export/pack.json").json()
    reach = preview["reach"]
    params = {"snapshot_id": preview.get("snapshot_id", "0" * 64)}
    html = api_client.get("/api/export/pack.html", params=params).text
    pdf = api_client.get("/api/export/pack.pdf", params=params).content
    converter = shutil.which("pdftotext")
    if converter is None:
        pytest.skip("pdftotext is needed to inspect PDF values")
    report = " ".join(
        subprocess.check_output([converter, "-layout", "-", "-"], input=pdf).decode().split()
    )
    assert reach["median"] == 123 and reach["n_areas"] == 3
    for item, value in {
        "Median destinations": int(reach["median"]),
        "Covered origins": reach["n_areas"],
    }.items():
        assert f'<th scope="row">{item}</th><td>{value}</td>' in html
        assert f"{item} {value}" in report
    assert preview["snapshot_id"] in html and preview["snapshot_id"] in report.replace(" ", "")


def test_pack_exports_overview_stop_coverage_values(api_client: TestClient) -> None:
    from aequitas.api.deps import country_warehouse

    params = {"region": "all", "urban_rural": "all"}
    with _coverage_warehouse() as db:
        api_client.app.dependency_overrides[country_warehouse] = lambda: db
        preview = api_client.get("/api/export/pack.json", params=params).json()
        assert [
            (area["area_code"], area["value"])
            for area in preview.get("coverage_map", {}).get("data", [])
        ] == [
            ("E12000005", 0),
            ("E12000006", 71.25),
        ]
        _assert_pack_values(
            api_client,
            params,
            preview["snapshot_id"],
            "Coverage map",
            [
                ("West Midlands (E12000005)", "0"),
                ("East of England (E12000006)", "71.25"),
            ],
        )


def _coverage_warehouse() -> duckdb.DuckDBPyConnection:

    db = duckdb.connect()
    db.execute(
        "CREATE TABLE section_results "
        "(region VARCHAR, urban_rural VARCHAR, section_id VARCHAR, stats JSON)"
    )
    db.execute("""
        INSERT INTO section_results VALUES
        ('E12000005', 'all', 'a3_walking_distance', '{"pct_covered": 0}'),
        ('E12000006', 'all', 'a3_walking_distance', '{"pct_covered": 71.25}')
    """)
    return db


def _assert_pack_values(
    client: TestClient,
    params: dict[str, str],
    snapshot: str,
    section: str,
    expected: list[tuple[str, str]],
) -> tuple[dict[tuple[str, str], str], str, str]:
    from decimal import Decimal

    params = {**params, "snapshot_id": snapshot}
    responses = {
        fmt: client.get(f"/api/export/pack.{fmt}", params=params) for fmt in ("csv", "html", "pdf")
    }
    assert all(response.status_code == 200 for response in responses.values())
    rows = {
        (group, item): value
        for group, item, value in list(csv.reader(io.StringIO(responses["csv"].text)))[1:]
    }
    converter = shutil.which("pdftotext")
    if converter is None:
        pytest.skip("pdftotext is needed to inspect PDF values")
    report = " ".join(
        subprocess.check_output(
            [converter, "-layout", "-", "-"],
            input=responses["pdf"].content,
        )
        .decode()
        .split()
    )
    for item, value in expected:
        actual = rows[(section, item)]
        if value == "":
            assert actual == ""
        else:
            assert Decimal(actual) == Decimal(value)
        assert (
            f'<th scope="row">{item}</th><td>{value or "Unavailable"}</td>'
            in responses["html"].text
        )
        assert f"{item} {value or 'Unavailable'}" in report
    return rows, responses["html"].text, report


def test_studio_decile_export_retains_observed_zero_and_unobserved_reasons(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aequitas.api.auth.dependencies import _DEV_TENANT_ID, _DEV_USER_ID
    from aequitas.api.routers import studio

    scope = {"country": "ireland", "region": "all", "urban_rural": "all"}
    monkeypatch.setitem(
        studio._JOBS,
        "gains",
        {
            "id": "gains",
            "status": "done",
            "user_id": _DEV_USER_ID,
            "tenant_id": _DEV_TENANT_ID,
            "patch": scope,
            "result": {
                "ok": True,
                "mode": "walk_to_stop",
                "people_gained": 12,
                "people_lost": 4,
                "n_areas": 2,
                "areas": [{"area": "a", "imd_decile": 1}, {"area": "b", "imd_decile": 2}],
                "deciles": [{"imd_decile": 1, "people_gained": 12, "people_lost": 4}],
            },
        },
    )
    params = {**scope, "studio_job": "gains"}
    preview = api_client.get("/api/export/pack.json", params=params).json()
    assert [
        (row["imd_decile"], row["people_gained"], row["people_lost"])
        for row in preview["studio"]["deciles"]
    ][:3] == [(1, 12, 4), (2, 0, 0), (3, None, None)]
    rows, html, report = _assert_pack_values(
        api_client,
        params,
        preview["snapshot_id"],
        "Studio decile",
        [
            ("HP decile 1 · People gained", "12"),
            ("HP decile 2 · People gained", "0"),
            ("HP decile 2 · People lost", "0"),
            ("HP decile 3 · People gained", ""),
            ("HP decile 3 · People lost", ""),
        ],
    )
    reason = "The run does not supply this decile observation."
    for field in ("gained", "lost"):
        assert rows[("Studio decile", f"HP decile 3 · People {field} reason")] == reason
    assert reason in html and reason in report


def test_closed_warehouse_gives_scored_area_count_its_own_reason() -> None:
    rows = {
        (section, item): value
        for section, item, value in list(
            csv.reader(
                io.StringIO(
                    pack_csv(pack_payload(None, region="all", urban_rural="all")),
                )
            )
        )[1:]
    }
    assert rows["Score", "Areas"] == ""
    assert rows.get(("Score", "Areas reason")) == "Warehouse not open."
