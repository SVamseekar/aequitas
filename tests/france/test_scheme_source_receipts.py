"""verify_source: names stay inside the source folder; staged links are allowed."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from aequitas.france.schemes import verify_source


def _receipt(path: Path) -> dict:
    data = path.read_bytes()
    return {
        "source_url": "https://example.org/x.csv",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def test_a_staged_link_to_a_read_only_mount_is_accepted(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    mount.mkdir()
    (mount / "tcu.csv").write_text("a,b\n1,2\n")
    folder = tmp_path / "raw"
    folder.mkdir()
    (folder / "tcu.csv").symlink_to(mount / "tcu.csv")
    verify_source(folder, "tcu.csv", _receipt(mount / "tcu.csv"))


@pytest.mark.parametrize("name", ["../tcu.csv", "sub/../../tcu.csv", "..", "", "/etc/tcu.csv"])
def test_a_name_leaving_the_folder_is_refused(tmp_path: Path, name: str) -> None:
    (tmp_path / "tcu.csv").write_text("a\n")
    folder = tmp_path / "raw"
    folder.mkdir()
    with pytest.raises(ValueError, match="Invalid source reference"):
        verify_source(folder, name, _receipt(tmp_path / "tcu.csv"))


def test_http_source_and_changed_bytes_are_refused(tmp_path: Path) -> None:
    (tmp_path / "tcu.csv").write_text("a\n")
    receipt = _receipt(tmp_path / "tcu.csv")
    with pytest.raises(ValueError, match="Invalid source reference"):
        verify_source(tmp_path, "tcu.csv", {**receipt, "source_url": "http://example.org"})
    (tmp_path / "tcu.csv").write_text("b\n")
    with pytest.raises(ValueError, match="Source receipt mismatch"):
        verify_source(tmp_path, "tcu.csv", receipt)


def test_a_nested_name_inside_the_folder_is_accepted(tmp_path: Path) -> None:
    (tmp_path / "aom_reports").mkdir()
    (tmp_path / "aom_reports" / "rtm.pdf").write_bytes(b"%PDF")
    verify_source(tmp_path, "aom_reports/rtm.pdf", _receipt(tmp_path / "aom_reports" / "rtm.pdf"))
