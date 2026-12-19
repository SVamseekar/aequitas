"""NAP harvest: alternate-URL recovery, zip validation, manifest. No network."""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from pathlib import Path

import pytest
import requests

from aequitas.france import nap_harvest as nh


def gtfs_bytes(*, drop: str | None = None) -> bytes:
    buf = io.BytesIO()
    members = {
        "stops.txt": "stop_id,stop_lat,stop_lon\ns1,48.8,2.3\n",
        "routes.txt": "route_id,route_type\nr1,3\n",
        "trips.txt": "route_id,service_id,trip_id\nr1,s,t1\n",
        "stop_times.txt": "trip_id,stop_id,stop_sequence,departure_time\nt1,s1,1,08:00:00\n",
    }
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in members.items():
            if name != drop:
                zf.writestr(name, text)
    return buf.getvalue()


class FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b"", payload=None):
        self.status_code = status
        self._body = body
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_content(self, size):
        yield self._body

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class FakeSession:
    """Maps URL -> FakeResponse (or an exception class to raise)."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        hit = self.routes.get(url, FakeResponse(404))
        if isinstance(hit, type) and issubclass(hit, Exception):
            raise hit("boom")
        return hit


def test_validate_gtfs_zip(tmp_path: Path):
    good = tmp_path / "good.zip"
    good.write_bytes(gtfs_bytes())
    assert nh.validate_gtfs_zip(good) == (True, "ok")

    html = tmp_path / "html.zip"
    html.write_bytes(b"<html>" + b"x" * 400 + b"</html>")
    assert nh.validate_gtfs_zip(html) == (False, "not-a-zip")

    partial = tmp_path / "partial.zip"
    partial.write_bytes(gtfs_bytes(drop="stop_times.txt"))
    ok, why = nh.validate_gtfs_zip(partial)
    assert not ok and why == "missing-stop_times"

    tiny = tmp_path / "tiny.zip"
    tiny.write_bytes(b"PK")
    assert nh.validate_gtfs_zip(tiny) == (False, "too-small")


def test_candidate_urls_order_dedup_and_archive_limit():
    row = {
        "resource_id": 7, "url": "https://data.gouv/r/abc", "original_url": "https://pub/x.zip",
        "conversions": [{"format": "GTFS", "url": "https://nap/conv.zip"}],
    }
    history = [{"url": f"https://archive/{i}.zip", "snapshot": f"2026-12-0{i}"} for i in range(1, 6)]
    cands = nh.candidate_urls(row, history)
    assert [c["kind"] for c in cands] == [
        "api-url", "nap-proxy", "original-url", "conversion", "nap-archive", "nap-archive", "nap-archive",
    ]
    assert cands[1]["url"] == "https://transport.data.gouv.fr/resources/7/download"
    assert len({c["url"] for c in cands}) == len(cands)
    # same url twice is tried once
    same = nh.candidate_urls({"resource_id": 1, "url": "u", "original_url": "u"})
    assert [c["url"] for c in same].count("u") == 1


def test_recover_one_falls_through_403_and_html_to_archive(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(nh, "sleep", lambda *_: None)
    body = gtfs_bytes()
    row = {"resource_id": 9, "url": "https://live/a", "original_url": "https://pub/b", "is_available": True}
    history = [{"url": "https://archive/9.zip", "snapshot": "2026-12-01T00:00:00Z"}]
    sess = FakeSession({
        "https://live/a": FakeResponse(403),
        "https://transport.data.gouv.fr/resources/9/download": FakeResponse(200, b"<html>login</html>" * 30),
        "https://pub/b": requests.exceptions.ConnectTimeout,
        "https://archive/9.zip": FakeResponse(200, body),
    })
    res = nh.recover_one(row, tmp_path, session=sess, history=history)
    assert res["recovered"] and res["used"]["kind"] == "nap-archive"
    assert res["sha256"] == hashlib.sha256(body).hexdigest()
    assert [a["outcome"] for a in res["attempts"]][:3] == ["http-403", "invalid-zip:not-a-zip", "connect-timeout"]
    assert (tmp_path / "9.zip").read_bytes() == body
    assert not list(tmp_path.glob("*.part"))


def test_recover_one_reports_reason_when_nothing_works(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(nh, "sleep", lambda *_: None)
    row = {"resource_id": 3, "url": "https://live/a", "original_url": None, "is_available": False}
    sess = FakeSession({"https://live/a": FakeResponse(403)})
    res = nh.recover_one(row, tmp_path, session=sess)
    assert not res["recovered"]
    assert not (tmp_path / "3.zip").exists() and not list(tmp_path.glob("*.part"))
    reason = nh.classify_reason(res["attempts"], False)
    assert "http-403" in reason and "http-404" in reason and "unavailable" in reason


def test_retry_on_transient_status_then_success(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(nh, "sleep", lambda *_: None)
    seq = [FakeResponse(503), FakeResponse(503), FakeResponse(200, gtfs_bytes())]

    class Flaky:
        def get(self, url, **kw):
            return seq.pop(0)

    out = tmp_path / "x.part"
    outcome, status = nh._stream(Flaky(), "https://x", out)
    assert (outcome, status) == ("ok", 200)


def test_harvest_end_to_end_manifest(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(nh, "sleep", lambda *_: None)
    raw = tmp_path / "raw"
    feeds = raw / "france" / "nap_gtfs"
    feeds.mkdir(parents=True)
    (feeds / "1.zip").write_bytes(gtfs_bytes())  # present
    (feeds / "99.zip").write_bytes(gtfs_bytes())  # orphan: not in the catalog
    body = gtfs_bytes()

    def res(i, url, avail=True):
        return {"id": i, "format": "GTFS", "url": url, "original_url": url + "-orig", "title": f"r{i}",
                "updated": "2026-11-30", "is_available": avail, "page_url": f"https://nap/{i}", "conversions": []}

    catalog = [
        {"datagouv_id": "dsA", "slug": "a", "title": "A", "licence": "lov2",
         "publisher": {"name": "Pub A"}, "resources": [res(1, "https://live/1"), res(2, "https://live/2")]},
        {"datagouv_id": "dsB", "slug": "b", "title": "B", "licence": "odc-odbl",
         "publisher": {"name": "Pub B"}, "resources": [res(3, "https://live/3")]},
    ]
    history = {
        "dsA": {"history": [{"resource_id": 2, "payload": {
            "permanent_url": "https://archive/2.zip", "download_datetime": "2026-12-01T00:00:00Z",
            "filesize": len(body), "resource_url": "https://live/2"}}]},
        "dsB": {"history": []},
    }
    sess = FakeSession({
        f"{nh.NAP_API}/datasets": FakeResponse(200, payload=catalog),
        f"{nh.NAP_API}/datasets/dsA": FakeResponse(200, payload=history["dsA"]),
        f"{nh.NAP_API}/datasets/dsB": FakeResponse(200, payload=history["dsB"]),
        "https://live/2": FakeResponse(403),
        "https://archive/2.zip": FakeResponse(200, body),
        "https://live/3": FakeResponse(403),
    })
    summary = nh.harvest(raw, workers=1, session=sess)
    assert summary["catalog"] == 3
    assert (summary["present"], summary["recovered"], summary["missing"], summary["orphan"]) == (1, 1, 1, 1)
    assert summary["usable_catalog_feeds"] == 2
    assert list(summary["missing_reasons"]) and "http-403" in next(iter(summary["missing_reasons"]))

    manifest = json.loads((raw / "france" / nh.MANIFEST_NAME).read_text())
    by_id = {f["resource_id"]: f for f in manifest["feeds"]}
    assert by_id[2]["status"] == "recovered" and by_id[2]["source_kind"] == "nap-archive"
    assert by_id[2]["vintage"] == "2026-12-01T00:00:00Z"
    assert by_id[2]["sha256"] == hashlib.sha256(body).hexdigest() and by_id[2]["licence"] == "lov2"
    assert by_id[1]["status"] == "present" and len(by_id[1]["sha256"]) == 64
    assert by_id[3]["status"] == "missing" and by_id[3]["licence"] == "odc-odbl"
    assert by_id[99]["status"] == "orphan"
    # orphan stays on disk (never deleted) but is excluded from the usable set
    assert (feeds / "99.zip").exists()
    assert {p.name for p in nh.manifest_feed_paths(raw)} == {"1.zip", "2.zip"}


def test_harvest_is_idempotent_for_recovered_feeds(tmp_path: Path):
    raw = tmp_path / "raw"
    feeds = raw / "france" / "nap_gtfs"
    feeds.mkdir(parents=True)
    (feeds / "5.zip").write_bytes(gtfs_bytes())
    row = {"id": 5, "format": "GTFS", "url": "https://live/5", "original_url": None, "title": "r",
           "updated": "2026-11-30", "is_available": True, "page_url": "p", "conversions": []}
    sess = FakeSession({f"{nh.NAP_API}/datasets": FakeResponse(200, payload=[
        {"datagouv_id": "d", "slug": "d", "title": "D", "licence": "lov2", "publisher": None, "resources": [row]}])})
    s1 = nh.harvest(raw, workers=1, session=sess)
    s2 = nh.harvest(raw, workers=1, session=sess)
    assert s1["present"] == s2["present"] == 1 and s2["missing"] == 0
    assert sess.calls.count("https://live/5") == 0  # nothing re-downloaded


def test_rerun_keeps_provenance_of_a_recovered_feed(tmp_path: Path):
    raw = tmp_path / "raw"
    feeds = raw / "france" / "nap_gtfs"
    feeds.mkdir(parents=True)
    row = {"id": 5, "format": "GTFS", "url": "https://live/5", "original_url": None, "title": "r",
           "updated": "2026-11-30", "is_available": True, "page_url": "p", "conversions": []}
    cat = FakeResponse(200, payload=[
        {"datagouv_id": "d", "slug": "d", "title": "D", "licence": "lov2", "publisher": None, "resources": [row]}])
    first = FakeSession({f"{nh.NAP_API}/datasets": cat, "https://live/5": FakeResponse(200, gtfs_bytes()),
                         f"{nh.NAP_API}/datasets/d": FakeResponse(200, payload={"history": []})})
    assert nh.harvest(raw, workers=1, session=first)["recovered"] == 1
    again = FakeSession({f"{nh.NAP_API}/datasets": cat})
    assert nh.harvest(raw, workers=1, session=again)["recovered"] == 1  # same bytes: still "recovered"
    entry = nh.read_manifest(raw)["feeds"][0]
    assert entry["source_url"] == "https://live/5" and entry["attempts"]


def _one_resource_catalog(url: str, updated: str) -> list[dict]:
    row = {"id": 5, "format": "GTFS", "url": url, "original_url": None, "title": "r", "updated": updated,
           "is_available": True, "page_url": "p", "conversions": []}
    return [{"datagouv_id": "d", "slug": "d", "title": "D", "licence": "lov2", "publisher": None, "resources": [row]}]


def _aged_feed(tmp_path: Path) -> tuple[Path, Path]:
    raw = tmp_path / "raw"
    feeds = raw / "france" / "nap_gtfs"
    feeds.mkdir(parents=True)
    (feeds / "5.zip").write_bytes(gtfs_bytes())
    os.utime(feeds / "5.zip", (1_755_000_000, 1_755_000_000))  # Aug 2025: older than `updated`
    return raw, feeds


def test_refresh_stale_replaces_and_archives_old_copy(tmp_path: Path):
    raw, feeds = _aged_feed(tmp_path)
    old = (feeds / "5.zip").read_bytes()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in nh.REQUIRED_MEMBERS:
            zf.writestr(name, "a,b\n1,2\n")
        zf.writestr("calendar.txt", "service_id\n")  # differs from the old copy
    fresh = buf.getvalue()
    sess = FakeSession({
        f"{nh.NAP_API}/datasets": FakeResponse(200, payload=_one_resource_catalog("https://live/5", "2026-11-30T00:00:00Z")),
        f"{nh.NAP_API}/datasets/d": FakeResponse(200, payload={"history": []}),
        "https://live/5": FakeResponse(200, fresh),
    })
    plain = nh.harvest(raw, workers=1, session=sess)
    assert plain["stale_feeds_on_disk"] == 1 and "https://live/5" not in sess.calls  # default never touches it
    summary = nh.harvest(raw, workers=1, session=sess, refresh_stale=True)
    assert summary["refreshed"] == 1
    kept = list((feeds / nh.SUPERSEDED_DIR).glob("5.*.zip"))
    assert len(kept) == 1 and kept[0].read_bytes() == old  # old copy preserved, not deleted
    assert (feeds / "5.zip").read_bytes() == fresh
    manifest = json.loads((raw / "france" / nh.MANIFEST_NAME).read_text())
    assert manifest["feeds"][0]["status"] == "refreshed"
    assert {p.name for p in nh.manifest_feed_paths(raw)} == {"5.zip"}


def test_failed_refresh_keeps_old_copy_and_says_why(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(nh, "sleep", lambda *_: None)
    raw, feeds = _aged_feed(tmp_path)
    sess = FakeSession({
        f"{nh.NAP_API}/datasets": FakeResponse(200, payload=_one_resource_catalog("https://live/5", "2026-11-30T00:00:00Z")),
        f"{nh.NAP_API}/datasets/d": FakeResponse(200, payload={"history": []}),
        "https://live/5": FakeResponse(403),
    })
    summary = nh.harvest(raw, workers=1, session=sess, refresh_stale=True)
    assert summary["present"] == 1 and summary["refreshed"] == 0
    row = json.loads((raw / "france" / nh.MANIFEST_NAME).read_text())["feeds"][0]
    assert row["stale"] is True and "http-403" in row["refresh_failed"]
    assert (feeds / "5.zip").exists()
