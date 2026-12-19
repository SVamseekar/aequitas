"""Robust/conditional GTFS fetch (no network; requests.get/head monkeypatched)."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
import requests
from loguru import logger

from aequitas.ingestion import download as dl

URL = "https://example.test/gtfs.zip"


def make_zip(tag: str = "a", n: int = 200) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("stops.txt", f"stop_id,{tag}\n" + "1,x\n" * n)
    return buf.getvalue()


class FakeResp:
    def __init__(self, status=200, body=b"", headers=None, break_after=None):
        self.status_code = status
        self.headers = headers or {}
        self._body = body
        self._break_after = break_after

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, chunk_size=1):
        if self._break_after is not None:
            yield self._body[: self._break_after]
            raise requests.ConnectionError("reset")
        yield self._body


@pytest.fixture
def net(monkeypatch):
    state = {"get": [], "head": [], "get_calls": [], "head_calls": []}

    def fake_get(url, **kw):
        state["get_calls"].append({"url": url, **kw})
        item = state["get"].pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def fake_head(url, **kw):
        state["head_calls"].append({"url": url, **kw})
        item = state["head"].pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(dl.requests, "get", fake_get)
    monkeypatch.setattr(dl.requests, "head", fake_head)
    monkeypatch.setattr(dl, "_sleep", lambda s: None)
    return state


def _ok(body: bytes, etag: str | None = None, **extra):
    h = {"Content-Length": str(len(body)), **extra}
    if etag:
        h["ETag"] = etag
    return FakeResp(200, body, h)


def _fetch(tmp_path: Path, **kw):
    live = tmp_path / "tfi" / "GTFS_All.zip"
    return live, dl.refresh_gtfs_zip(
        (URL,), live, raw_dir=tmp_path, source="tfi", min_bytes=100, backoff=0, **kw
    )


def test_first_fetch_writes_snapshot_live_and_meta(tmp_path, net):
    body = make_zip("v1")
    net["get"] = [_ok(body, etag='"v1"')]
    live, res = _fetch(tmp_path, stamp="20260101")
    assert res.changed
    assert live.read_bytes() == body
    assert (tmp_path / "snapshots" / "20260101" / "tfi" / "GTFS_All.zip").exists()
    meta = json.loads((tmp_path / "tfi" / "GTFS_All.zip.meta.json").read_text())
    assert meta["url"] == URL and meta["size"] == len(body) and meta["etag"] == '"v1"'
    assert len(meta["sha256"]) == 64 and meta["fetched_at"].endswith("+00:00")
    assert net["get_calls"][0]["headers"]["User-Agent"] == "aequitas-pipeline/1.0"


def test_changed_etag_redownloads_and_keeps_old(tmp_path, net):
    old, new = make_zip("old"), make_zip("new")
    net["get"] = [_ok(old, etag='"v1"')]
    live, _ = _fetch(tmp_path, stamp="20260101")
    net["head"] = [FakeResp(200, headers={"ETag": '"v2"'})]
    net["get"] = [_ok(new, etag='"v2"')]
    _, res = _fetch(tmp_path, stamp="20260202")
    assert res.changed
    assert live.read_bytes() == new
    # old file still preserved in its dated snapshot
    assert (tmp_path / "snapshots" / "20260101" / "tfi" / "GTFS_All.zip").read_bytes() == old


def test_regular_file_live_archived_with_old_date(tmp_path, net):
    live = tmp_path / "tfi" / "GTFS_All.zip"
    live.parent.mkdir(parents=True)
    old = make_zip("legacy")
    live.write_bytes(old)  # legacy regular file, no sidecar
    net["get"] = [_ok(make_zip("fresh"), etag='"n"')]
    _fetch(tmp_path, stamp="20260303")
    archived = [p for p in live.parent.glob("GTFS_All.*.zip")]
    assert len(archived) == 1 and archived[0].read_bytes() == old
    assert live.read_bytes() != old


def test_unchanged_keeps_and_logs(tmp_path, net):
    net["get"] = [_ok(make_zip("v1"), etag='"v1"')]
    live, _ = _fetch(tmp_path, stamp="20260101")
    before = live.read_bytes()
    net["head"] = [FakeResp(200, headers={"ETag": '"v1"'})]
    msgs: list[str] = []
    sink = logger.add(lambda m: msgs.append(str(m)), level="INFO")
    try:
        _, res = _fetch(tmp_path, stamp="20260202")
    finally:
        logger.remove(sink)
    assert not res.changed
    assert live.read_bytes() == before
    assert net["get"] == [] and len(net["get_calls"]) == 1
    assert any("unchanged at source" in m for m in msgs)


def test_missing_meta_forces_download(tmp_path, net):
    live = tmp_path / "tfi" / "GTFS_All.zip"
    live.parent.mkdir(parents=True)
    live.write_bytes(make_zip("stale"))
    fresh = make_zip("fresh")
    net["get"] = [_ok(fresh)]
    _, res = _fetch(tmp_path, stamp="20260404")
    assert res.changed and live.read_bytes() == fresh
    assert net["head_calls"] == []  # no meta -> straight to GET


def test_refresh_false_keeps_valid_file(tmp_path, net):
    live = tmp_path / "tfi" / "GTFS_All.zip"
    live.parent.mkdir(parents=True)
    live.write_bytes(make_zip("stale"))
    _, res = _fetch(tmp_path, refresh=False)
    assert not res.changed and net["get_calls"] == [] and net["head_calls"] == []


def test_no_validators_redownloads(tmp_path, net):
    net["get"] = [_ok(make_zip("v1"))]
    live, _ = _fetch(tmp_path, stamp="20260101")
    net["head"] = [FakeResp(200, headers={})]
    net["get"] = [_ok(make_zip("v2"))]
    _, res = _fetch(tmp_path, stamp="20260202")
    assert res.changed


def test_short_html_body_retries_then_fails_loudly_and_keeps_live(tmp_path, net):
    live = tmp_path / "tfi" / "GTFS_All.zip"
    live.parent.mkdir(parents=True)
    old = make_zip("keep")
    live.write_bytes(old)
    html = b"<html>blocked</html>" * 5
    net["get"] = [_ok(html) for _ in range(4)]
    with pytest.raises(dl.DownloadError, match="after 4 attempts"):
        _fetch(tmp_path, stamp="20260505")
    assert len(net["get_calls"]) == 4
    assert live.read_bytes() == old  # validation failure leaves live intact
    assert not list((tmp_path / "snapshots").rglob("*.part"))


def test_5xx_then_success(tmp_path, net):
    body = make_zip("ok")
    net["get"] = [FakeResp(503), requests.ConnectionError("boom"), _ok(body, etag='"e"')]
    live, res = _fetch(tmp_path, stamp="20260101")
    assert res.changed and live.read_bytes() == body
    assert len(net["get_calls"]) == 3


def test_4xx_fails_fast(tmp_path, net):
    net["get"] = [FakeResp(404)]
    with pytest.raises(dl.DownloadError, match="HTTP 404"):
        _fetch(tmp_path, stamp="20260101")
    assert len(net["get_calls"]) == 1


def test_resume_with_range(tmp_path, net):
    body = make_zip("resume", n=2000)
    cut = len(body) // 2
    first = FakeResp(200, body, {"Content-Length": str(len(body))}, break_after=cut)
    second = FakeResp(206, body[cut:], {"Content-Length": str(len(body) - cut)})
    net["get"] = [first, second]
    live, res = _fetch(tmp_path, stamp="20260101")
    assert live.read_bytes() == body
    assert net["get_calls"][1]["headers"]["Range"] == f"bytes={cut}-"


def test_resume_ignored_by_server_restarts(tmp_path, net):
    body = make_zip("restart", n=2000)
    cut = len(body) // 3
    first = FakeResp(200, body, {"Content-Length": str(len(body))}, break_after=cut)
    second = _ok(body)  # server ignores Range -> full 200
    net["get"] = [first, second]
    live, _ = _fetch(tmp_path, stamp="20260101")
    assert live.read_bytes() == body


def test_corrupt_zip_rejected(tmp_path, net):
    good = make_zip("x")
    bad = bytearray(good)
    bad[40] ^= 0xFF  # flip a data byte -> CRC mismatch in testzip
    live = tmp_path / "tfi" / "GTFS_All.zip"
    live.parent.mkdir(parents=True)
    live.write_bytes(good)
    net["get"] = [_ok(bytes(bad)) for _ in range(4)]
    with pytest.raises(dl.DownloadError):
        _fetch(tmp_path, stamp="20260101")
    assert live.read_bytes() == good


def test_public_wrappers_signature_compatible(tmp_path, net):
    from aequitas.ireland.download import download_tfi_gtfs
    from aequitas.netherlands.download import download_ovapi_gtfs

    body = make_zip("pub", n=400_000)  # > 1 MB min for both wrappers
    assert len(body) > 1_000_000
    net["get"] = [_ok(body, etag='"t"')]
    p = download_tfi_gtfs(tmp_path)
    assert p == tmp_path / "tfi" / "GTFS_All.zip" and p.read_bytes() == body
    net["get"] = [_ok(body, etag='"o"')]
    q = download_ovapi_gtfs(tmp_path)
    assert q == tmp_path / "ovapi" / "gtfs-nl.zip" and q.read_bytes() == body
