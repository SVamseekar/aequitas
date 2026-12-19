"""A matching ETag never keeps a local file that fails size / zip validation."""

from __future__ import annotations

import json

from .test_download_refresh import FakeResp, _fetch, _ok, make_zip, net  # noqa: F401  (net is a fixture)


def _prime(tmp_path, net, body: bytes):
    net["get"] = [_ok(body, etag='"v1"')]
    live, _ = _fetch(tmp_path, stamp="20260101")
    return live


def test_etag_match_with_size_mismatch_redownloads(tmp_path, net) -> None:
    good = make_zip("v1")
    live = _prime(tmp_path, net, good)
    swapped = make_zip("zz", n=300)  # still a valid zip, but not the file the sidecar describes
    live.write_bytes(swapped)
    net["head"] = [FakeResp(200, headers={"ETag": '"v1"'})]  # remote says: unchanged
    net["get"] = [_ok(good, etag='"v1"')]
    _, res = _fetch(tmp_path, stamp="20260202")
    assert res.changed and "sidecar size" in res.reason
    assert live.read_bytes() == good
    assert json.loads((tmp_path / "tfi" / "GTFS_All.zip.meta.json").read_text())["size"] == len(good)


def test_etag_match_with_corrupt_zip_of_recorded_size_redownloads(tmp_path, net) -> None:
    good = make_zip("v1")
    live = _prime(tmp_path, net, good)
    live.write_bytes(b"\x00" * len(good))  # same size as the sidecar, not a zip
    net["head"] = [FakeResp(200, headers={"ETag": '"v1"'})]
    net["get"] = [_ok(good, etag='"v1"')]
    _, res = _fetch(tmp_path, stamp="20260202")
    assert res.changed and "not a valid zip" in res.reason
    assert live.read_bytes() == good
    assert net["head"] != []  # HEAD was never consulted: validation comes first


def test_intact_file_with_matching_etag_is_still_kept(tmp_path, net) -> None:
    good = make_zip("v1")
    live = _prime(tmp_path, net, good)
    net["head"] = [FakeResp(200, headers={"ETag": '"v1"'})]
    _, res = _fetch(tmp_path, stamp="20260202")
    assert not res.changed and live.read_bytes() == good
