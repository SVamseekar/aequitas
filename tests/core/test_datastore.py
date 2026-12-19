"""DataStore: path resolution, remote parsing, pull/push, API config wiring."""

from __future__ import annotations

import multiprocessing
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Event as ProcessEvent
from pathlib import Path
from threading import Event
from typing import BinaryIO
from unittest.mock import AsyncMock, Mock

import pytest
from click.testing import CliRunner
from loguru import logger

from aequitas.core import datastore
from aequitas.core.datastore import (
    HuggingFaceRemote,
    LocalDirRemote,
    data_dir,
    ensure_profile,
    matches,
    profile_patterns,
    pull,
    push,
    remote_from_url,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(datastore.ENV_DATA_DIR, raising=False)
    monkeypatch.delenv(datastore.ENV_DATA_REMOTE, raising=False)


def _write(root: Path, rel: str, text: str = "x") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    import huggingface_hub
    from huggingface_hub import constants

    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.delenv("HUGGING_FACE_HUB_TOKEN", raising=False)
    monkeypatch.setattr(constants, "HF_TOKEN_PATH", str(tmp_path / "hub-token"))
    monkeypatch.setattr(constants, "HF_HUB_DISABLE_IMPLICIT_TOKEN", False)
    api = Mock()
    api.return_value.repo_info.return_value.sha = "commit"
    snapshot = Mock()
    monkeypatch.setattr(huggingface_hub, "HfApi", api)
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", snapshot)
    monkeypatch.setattr(huggingface_hub, "snapshot_download", Mock(side_effect=AssertionError))
    return api, snapshot


# ── path resolution ──────────────────────────────────────────────────────────


def test_data_dir_defaults_to_repo_data() -> None:
    assert data_dir() == datastore.PROJECT_ROOT / "data"


def test_data_dir_respects_project_root(tmp_path: Path) -> None:
    assert data_dir(tmp_path) == tmp_path / "data"


def test_env_overrides_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(tmp_path / "cache"))
    assert data_dir() == (tmp_path / "cache").resolve()
    assert data_dir(Path("/elsewhere")) == (tmp_path / "cache").resolve()


def test_pipeline_and_api_config_follow_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aequitas.api.config import ApiConfig
    from aequitas.core.config import PipelineConfig

    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(tmp_path))
    root = tmp_path.resolve()
    cfg = PipelineConfig()
    assert cfg.raw_dir == root / "raw"
    assert cfg.processed_dir == root / "processed"
    assert cfg.warehouse_path == root / "aequitas.duckdb"
    api = ApiConfig()
    assert api.db_path == root / "aequitas.duckdb"
    assert api.france_db_path == root / "aequitas_france.duckdb"
    assert api.ireland_faiss_index_path == root / "ireland" / "faiss_index.bin"


def test_explicit_api_env_var_still_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aequitas.api.config import ApiConfig

    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(tmp_path))
    monkeypatch.setenv("AEQUITAS_DB_PATH", "/custom/en.duckdb")
    assert ApiConfig().db_path == Path("/custom/en.duckdb")


# ── remote URL parsing ───────────────────────────────────────────────────────


def test_hf_url_full_form() -> None:
    remote = remote_from_url("hf://datasets/owner/repo@v1")
    assert isinstance(remote, HuggingFaceRemote)
    assert (remote.repo_id, remote.repo_type, remote.revision) == ("owner/repo", "dataset", "v1")


def test_hf_url_short_form_defaults_to_dataset() -> None:
    remote = remote_from_url("hf://owner/repo")
    assert isinstance(remote, HuggingFaceRemote)
    assert (remote.repo_id, remote.repo_type, remote.revision) == ("owner/repo", "dataset", None)


def test_file_url(tmp_path: Path) -> None:
    remote = remote_from_url(f"file://{tmp_path}")
    assert isinstance(remote, LocalDirRemote)
    assert remote.root == tmp_path


@pytest.mark.parametrize("url", ["s3://bucket/x", "hf://onlyowner", "nonsense"])
def test_unknown_or_bad_url_raises(url: str) -> None:
    with pytest.raises(ValueError):
        remote_from_url(url)


# ── matching ─────────────────────────────────────────────────────────────────


def test_app_profile_takes_runtime_files_not_raw_or_backups() -> None:
    app = profile_patterns("app")
    assert matches("aequitas.duckdb", app)
    assert matches("ireland/faiss_index.bin", app)
    assert matches("processed/reach/lsoa_access_bands.parquet", app)
    assert not matches("raw/bods/gtfs.zip", app)
    assert not matches("aequitas.duckdb.bak", app)


def test_excluded_files_never_match_even_with_all() -> None:
    everything = profile_patterns("all")
    for rel in (
        "x.duckdb.tmp",
        "a.wal",
        "chat_rate_limit.sqlite",
        "logs/refresh.log",
        "nested/chat_rate_limit.sqlite-journal",
        ".cache/huggingface/file.metadata",
        "processed/.cache/file.metadata",
        "processed/.aequitas-sync-ab12/file.txt",
    ):
        assert not matches(rel, everything)


def test_unknown_profile_raises() -> None:
    with pytest.raises(ValueError):
        profile_patterns("nope")


# ── pull / push round trip ───────────────────────────────────────────────────


def test_push_then_pull_round_trip(tmp_path: Path) -> None:
    local, store, fresh = tmp_path / "local", tmp_path / "store", tmp_path / "fresh"
    _write(local, "refresh_state.json", "state")
    _write(local, "processed/a.parquet", "p")
    _write(local, "raw/big.zip", "raw")
    _write(local, "chat_rate_limit.sqlite", "secret")
    remote = LocalDirRemote(root=store, url="file://store")

    pushed = push(profile_patterns("all"), remote=remote, src=local)
    assert pushed.transferred == ["processed/a.parquet", "raw/big.zip", "refresh_state.json"]
    assert not (store / "chat_rate_limit.sqlite").exists()

    pulled = pull(profile_patterns("app"), remote=remote, dest=fresh)
    assert pulled.transferred == ["processed/a.parquet", "refresh_state.json"]
    assert (fresh / "refresh_state.json").read_text() == "state"
    assert not (fresh / "raw").exists()


def test_pull_skips_files_already_local_unless_overwrite(tmp_path: Path) -> None:
    store, local = tmp_path / "store", tmp_path / "local"
    _write(store, "refresh_state.json", "remote")
    _write(local, "refresh_state.json", "local")
    remote = LocalDirRemote(root=store)

    assert pull(("*",), remote=remote, dest=local).transferred == []
    assert (local / "refresh_state.json").read_text() == "local"

    assert pull(("*",), remote=remote, dest=local, overwrite=True).transferred == [
        "refresh_state.json"
    ]
    assert (local / "refresh_state.json").read_text() == "remote"


def test_pull_without_remote_raises(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        pull(("*",), dest=tmp_path)


# ── ensure_profile (API startup) ─────────────────────────────────────────────


def test_ensure_profile_is_noop_without_remote() -> None:
    assert ensure_profile("app") is None


def test_ensure_profile_fills_data_dir_from_env_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, local = tmp_path / "store", tmp_path / "local"
    _write(store, "ireland/faiss_metadata.json", "[]")
    _write(store, "raw/x.zip", "raw")
    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(local))
    monkeypatch.setenv(datastore.ENV_DATA_REMOTE, f"file://{store}")

    report = ensure_profile("app")
    assert report is not None and report.transferred == ["ireland/faiss_metadata.json"]
    assert (local / "ireland/faiss_metadata.json").exists()
    assert not (local / "raw").exists()


def test_ensure_profile_logs_and_survives_remote_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Broken(LocalDirRemote):
        def list_files(self) -> list[str]:
            raise ConnectionError("offline")

    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(tmp_path))
    monkeypatch.setattr(datastore, "get_remote", lambda: Broken(root=Path("/nowhere")))
    assert ensure_profile("app") is None


def test_hub_pull_filters_cache_and_only_installs_requested_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub: tuple[Mock, Mock]
) -> None:
    api, snapshot = hub
    local = tmp_path / "local"
    _write(local, "processed/existing.json", "local")
    monkeypatch.setenv("HF_TOKEN", "fake-env-token")
    _write(tmp_path, "hub-token", "fake-cache-token")
    remote = remote_from_url("hf://datasets/owner/repo@pinned")
    files = [
        "processed/existing.json",
        "raw/file[1].zip",
        "raw/file1.zip",
        ".gitattributes",
        ".cache/huggingface/old.metadata",
        "raw/.cache/huggingface/nested.metadata",
    ]
    api.return_value.list_repo_files.return_value = files

    def download(*, local_dir: Path, filename: str, **kwargs: object) -> None:
        assert filename in files
        _write(local_dir, filename, "downloaded")
        _write(local_dir, ".cache/huggingface/download/new.metadata")

    snapshot.side_effect = download
    report = pull(("*[[]*", "processed/*", "*.metadata"), remote=remote, dest=local)

    assert report.matched == 2
    assert report.transferred == ["raw/file[1].zip"]
    assert (local / "raw/file[1].zip").read_text() == "downloaded"
    assert not (local / "raw/file1.zip").exists()
    assert (local / "processed/existing.json").read_text() == "local"
    assert {path.name for path in local.iterdir()} == {"processed", "raw"}
    assert all(call.kwargs == {"token": "fake-env-token"} for call in api.call_args_list)
    api.return_value.list_repo_files.assert_called_once_with(
        "owner/repo", repo_type="dataset", revision="pinned"
    )
    snapshot.assert_called_once_with(
        repo_id="owner/repo",
        repo_type="dataset",
        revision="commit",
        token="fake-env-token",
        local_dir=snapshot.call_args.kwargs["local_dir"],
        filename="raw/file[1].zip",
    )
    assert pull(("*[[]*",), remote=remote, dest=local).transferred == []
    assert snapshot.call_count == 1
    assert pull(("processed/*",), remote=remote, dest=local, overwrite=True).transferred == [
        "processed/existing.json"
    ]
    assert (local / "processed/existing.json").read_text() == "downloaded"


def test_hub_cli_push_uses_cached_token_and_excludes_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub: tuple[Mock, Mock]
) -> None:
    from aequitas.pipeline.cli import main

    api, snapshot = hub
    local = tmp_path / "local"
    _write(tmp_path, "hub-token", "fake-cache-token\n")
    _write(local, "processed/keep.json")
    _write(local, ".cache/huggingface/stale.metadata")
    _write(local, "processed/.cache/huggingface/stale.metadata")
    _write(local, "chat_rate_limit.sqlite")
    _write(local, "chat_rate_limit.sqlite-journal")
    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(local))
    monkeypatch.setenv(datastore.ENV_DATA_REMOTE, "hf://datasets/owner/repo@branch")

    result = CliRunner().invoke(main, ["data", "push", "--profile", "all"])

    assert result.exit_code == 0
    assert "pushed 1 files" in result.output
    assert "fake-cache-token" not in result.output
    api.assert_called_once_with(token="fake-cache-token")
    api.return_value.upload_folder.assert_called_once_with(
        repo_id="owner/repo",
        repo_type="dataset",
        revision="branch",
        folder_path=api.return_value.upload_folder.call_args.kwargs["folder_path"],
        allow_patterns=["processed/keep.json"],
        commit_message="data: sync from aequitas",
    )
    snapshot.assert_not_called()


@pytest.mark.parametrize("download_raises", [False, True])
def test_hub_pull_failure_cleans_staging_and_hides_sdk_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub: tuple[Mock, Mock], download_raises: bool
) -> None:
    api, snapshot = hub
    local = tmp_path / "local"
    _write(local, "processed/existing.json", "local")
    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(local))
    monkeypatch.setenv(datastore.ENV_DATA_REMOTE, "hf://datasets/owner/repo")
    api.return_value.list_repo_files.return_value = ["processed/missing.json"]

    def download(*, local_dir: Path, **kwargs: object) -> None:
        _write(local_dir, ".cache/huggingface/incomplete")
        if download_raises:
            raise ConnectionError("private SDK error payload")

    snapshot.side_effect = download
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)))
    try:
        assert ensure_profile("app") is None
    finally:
        logger.remove(sink)
    assert any("failed" in message for message in messages)
    assert all("private SDK error payload" not in message for message in messages)
    assert list(local.iterdir()) == [local / "processed"]
    assert list((local / "processed").iterdir()) == [local / "processed/existing.json"]
    assert (local / "processed/existing.json").read_text() == "local"


def test_api_startup_serves_pulled_ops_rollup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub: tuple[Mock, Mock]
) -> None:
    from fastapi.testclient import TestClient

    from aequitas.api.app import create_app
    from aequitas.api.auth import db

    api, snapshot = hub
    rel = "ops/france/latest.json"
    from huggingface_hub import RepoFile

    api.return_value.get_paths_info.return_value = [
        RepoFile(path=rel, size=20, oid="x"),
        RepoFile(path="packs/france/old/warehouse.duckdb", size=400, oid="x"),
    ]

    def download(*, local_dir: Path, filename: str, **kwargs: object) -> None:
        assert filename == rel
        _write(local_dir, rel, '{"country": "france"}')
        _write(local_dir, ".cache/huggingface/download/latest.json.metadata")

    snapshot.side_effect = download
    monkeypatch.setattr(db, "get_pool", AsyncMock())
    monkeypatch.setattr(db, "run_migrations", AsyncMock())
    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(tmp_path))
    monkeypatch.setenv(datastore.ENV_DATA_REMOTE, "hf://datasets/owner/repo")
    monkeypatch.delenv("AEQUITAS_OPS_DIR", raising=False)
    monkeypatch.setenv("DATABASE_URL", "")

    with TestClient(create_app()) as client:
        response = client.get("/api/ops", params={"country": "france"})

    assert response.status_code == 200
    assert response.json() == {"country": "france"}
    assert not (tmp_path / ".cache").exists()
    api.assert_called_once_with(token=False)
    api.return_value.list_repo_files.assert_not_called()
    requested = api.return_value.get_paths_info.call_args.args[1]
    assert "packs/france/old/warehouse.duckdb" not in requested
    snapshot.assert_called_once()


def test_path_defaults_from_another_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aequitas.api.config import ApiConfig
    from aequitas.core.config import PipelineConfig
    from aequitas.warehouse.packs import packs_root

    monkeypatch.chdir(tmp_path)
    for name in (
        "AEQUITAS_DB_PATH",
        "AEQUITAS_FAISS_INDEX",
        "AEQUITAS_PACKS_DIR",
        "AEQUITAS_PROJECT_ROOT",
    ):
        monkeypatch.delenv(name, raising=False)
    assert ApiConfig().db_path == Path("data/aequitas.duckdb")
    assert ApiConfig().ireland_db_path == Path("data/aequitas_ireland.duckdb")
    assert PipelineConfig().faiss_index_path == Path("data/faiss_index.bin")
    assert PipelineConfig().warehouse_path == datastore.PROJECT_ROOT / "data/aequitas.duckdb"
    assert packs_root() == Path("data/packs")


@pytest.mark.parametrize("backend", ["hub", "directory"])
def test_pull_preserves_racing_warehouse_and_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub: tuple[Mock, Mock], backend: str
) -> None:
    rel = "current.duckdb"
    local, store = tmp_path / "local", tmp_path / "store"
    _write(store, rel, "remote")
    api, download = hub
    api.return_value.list_repo_files.return_value = [rel]

    # Install a pipeline result at the last possible moment, after selection
    # and download, immediately before the kernel publication operation.
    link = os.link

    def racing_link(src: Path, dst: Path) -> None:
        _write(local, "pipeline.tmp", "pipeline")
        (local / "pipeline.tmp").replace(dst)
        _write(local, rel + ".wal", "live WAL")
        link(src, dst)

    monkeypatch.setattr(os, "link", racing_link)
    download.side_effect = lambda *, local_dir, filename, **_: _write(local_dir, filename, "remote")
    remote = remote_from_url("hf://owner/repo") if backend == "hub" else LocalDirRemote(store)
    report = pull(("*",), remote=remote, dest=local)
    assert report.transferred == []
    assert (local / rel).read_text() == "pipeline"
    assert (local / (rel + ".wal")).read_text() == "live WAL"


def test_pull_quarantines_only_orphan_wal(tmp_path: Path) -> None:
    import duckdb

    store, local = tmp_path / "store", tmp_path / "local"
    store.mkdir()
    rel = "current.duckdb"
    with duckdb.connect(str(store / rel)) as conn:
        conn.execute("CREATE TABLE records AS SELECT 42 AS id")
    _write(local, rel + ".wal", "stale WAL")
    _write(store, rel + ".wal", "excluded remote WAL")
    assert pull(("*",), remote=LocalDirRemote(store), dest=local).transferred == [rel]
    assert not (local / (rel + ".wal")).exists()
    assert [p.read_text() for p in local.glob(".aequitas-sync-*/current.duckdb.wal")] == [
        "stale WAL"
    ]
    with duckdb.connect(str(local / rel), read_only=True) as conn:
        assert conn.execute("SELECT id FROM records").fetchone() == (42,)


def _pull_worker(
    root: Path, store: Path, ready: ProcessEvent, release: ProcessEvent, result: Queue
) -> None:
    class PausingRemote(LocalDirRemote):
        def download(
            self, paths: list[str], staging: Path, *, missing_ok: bool, cancelled: Event
        ) -> list[str]:
            result.put("download")
            assert release.wait(10)
            return super().download(paths, staging, missing_ok=missing_ok, cancelled=cancelled)

    ready.set()
    report = pull(("*",), remote=PausingRemote(store), dest=root)
    result.put(report.transferred)


def test_two_process_pulls_share_one_download(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    store, local = tmp_path / "store", tmp_path / "local"
    _write(store, "rollup.json")
    ready, release, result = ctx.Event(), ctx.Event(), ctx.Queue()
    workers = [
        ctx.Process(target=_pull_worker, args=(local, store, ready, release, result))
        for _ in range(2)
    ]
    workers[0].start()
    assert result.get(timeout=10) == "download"
    ready.clear()
    workers[1].start()
    try:
        assert ready.wait(10)
        from queue import Empty

        with pytest.raises(Empty):
            result.get(timeout=0.25)
    finally:
        release.set()
        for worker in workers:
            worker.join(10)
    assert [worker.exitcode for worker in workers] == [0, 0]
    assert sorted([result.get(timeout=1), result.get(timeout=1)]) == [[], ["rollup.json"]]


def test_push_stages_checkpointed_database_and_isolates_sdk_cache(
    tmp_path: Path, hub: tuple[Mock, Mock]
) -> None:
    import duckdb

    api, _ = hub
    local = tmp_path / "local"
    _write(local, ".cache/private")
    database = local / "live.duckdb"
    staged = []
    # Preserve a committed, uncheckpointed generation as after an unclean exit.
    seed = tmp_path / "seed.db"
    with duckdb.connect(str(seed)) as writer:
        writer.execute("CREATE TABLE records AS SELECT 1 AS id")
        shutil.copyfile(seed, database)
        shutil.copyfile(f"{seed}.wal", f"{database}.wal")

    def upload(*, folder_path: Path, **kwargs: object) -> None:
        assert not folder_path.is_relative_to(local)
        assert list(folder_path.iterdir()) == [folder_path / database.name]
        assert not Path(f"{database}.wal").exists()
        _write(folder_path, ".cache/huggingface/sdk.metadata")
        with duckdb.connect(str(database)) as writer:
            writer.execute("INSERT INTO records VALUES (2)")
        with duckdb.connect(str(folder_path / database.name), read_only=True) as reader:
            assert reader.execute("SELECT * FROM records").fetchall() == [(1,)]
        staged.append(folder_path)

    api.return_value.upload_folder.side_effect = upload
    assert push(("*",), remote=remote_from_url("hf://owner/repo"), src=local).transferred == [
        database.name
    ]
    assert not staged[0].exists()
    assert not (local / ".cache/huggingface").exists()


def test_startup_opens_explicit_warehouse_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import duckdb
    from fastapi.testclient import TestClient

    from aequitas.api import deps
    from aequitas.api.app import create_app
    from aequitas.api.auth import db

    local, store = tmp_path / "local", tmp_path / "store"
    store.mkdir()
    with duckdb.connect(str(store / "aequitas.duckdb")) as conn:
        conn.execute("CREATE TABLE records AS SELECT 57 AS id")
    _write(store, "packs/france/old/warehouse.duckdb")
    _write(store, "faiss_index.bin", "unpaired")
    target = tmp_path / "mount/custom.db"
    _write(target.parent, target.name + ".wal", "stale WAL")
    monkeypatch.setenv("AEQUITAS_DB_PATH", str(target))
    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(local))
    monkeypatch.setenv(datastore.ENV_DATA_REMOTE, store.as_uri())
    monkeypatch.setattr(db, "get_pool", AsyncMock())
    monkeypatch.setattr(db, "run_migrations", AsyncMock())
    with TestClient(create_app()), deps.resolve_country_db("england") as reader:
        assert reader.execute("SELECT id FROM records").fetchone() == (57,)
    assert not (local / "aequitas.duckdb").exists()
    assert not (local / "packs").exists()


def test_startup_timeout_serves_before_remote_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub: tuple[Mock, Mock]
) -> None:
    from fastapi.testclient import TestClient
    from huggingface_hub import RepoFile

    from aequitas.api.app import create_app
    from aequitas.api.auth import db

    api, download = hub
    started, release, served = Event(), Event(), Event()
    local = tmp_path / "local"
    rel = "ops/france/latest.json"
    api.return_value.get_paths_info.return_value = [
        RepoFile(path=rel, size=2, oid="x"),
        RepoFile(path="ops/ireland/latest.json", size=2, oid="x"),
    ]

    def slow(*, local_dir: Path, **kwargs: object) -> None:
        started.set()
        assert release.wait(10)
        _write(local_dir, rel, "{}")

    download.side_effect = slow
    monkeypatch.setenv("AEQUITAS_DATA_STARTUP_TIMEOUT", "0.2")
    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(local))
    monkeypatch.setenv(datastore.ENV_DATA_REMOTE, "hf://owner/repo")
    monkeypatch.setattr(db, "get_pool", AsyncMock())
    monkeypatch.setattr(db, "run_migrations", AsyncMock())

    def serve() -> None:
        with TestClient(create_app()) as client:
            assert client.get("/api/ops", params={"country": "france"}).status_code == 404
            served.set()

    messages = []
    sink = logger.add(lambda message: messages.append(str(message)))
    try:
        with ThreadPoolExecutor() as pool:
            request = pool.submit(serve)
            try:
                assert started.wait(5)
                assert served.wait(3)
            finally:
                release.set()
            request.result(timeout=10)
    finally:
        logger.remove(sink)
    assert any("timed out" in msg and "missing data" in msg for msg in messages)
    assert not (local / rel).exists()
    download.assert_called_once()


def test_busy_warehouse_refuses_overwrite_and_push(tmp_path: Path, hub: tuple[Mock, Mock]) -> None:
    import duckdb

    local, store = tmp_path / "local", tmp_path / "store"
    local.mkdir()
    store.mkdir()
    rel = "current.duckdb"
    with duckdb.connect(str(store / rel)) as conn:
        conn.execute("CREATE TABLE incoming AS SELECT 1")
    with duckdb.connect(str(local / rel)) as writer:
        writer.execute("CREATE TABLE records AS SELECT 7 AS id")
        with pytest.raises(duckdb.Error):
            pull(("*",), remote=LocalDirRemote(store), dest=local, overwrite=True)
        with pytest.raises(duckdb.Error):
            push(("*",), remote=remote_from_url("hf://owner/repo"), src=local)
        hub[0].return_value.upload_folder.assert_not_called()
        writer.execute("INSERT INTO records VALUES (8)")
    with duckdb.connect(str(local / rel), read_only=True) as reader:
        assert reader.execute("SELECT * FROM records ORDER BY id").fetchall() == [(7,), (8,)]
    assert pull(("*",), remote=LocalDirRemote(store), dest=local, overwrite=True).transferred == [
        rel
    ]
    with duckdb.connect(str(local / rel), read_only=True) as reader:
        assert reader.execute("SELECT * FROM incoming").fetchall() == [(1,)]


def test_push_aborts_if_pipeline_replaces_source_during_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub: tuple[Mock, Mock]
) -> None:
    import duckdb

    local = tmp_path / "live"
    local.mkdir()
    target = local / "current.duckdb"
    next_generation = tmp_path / "pipeline.tmp"
    for path, generation in ((target, 1), (next_generation, 2)):
        with duckdb.connect(str(path)) as conn:
            conn.execute("CREATE TABLE records AS SELECT ? AS generation", [generation])

    copy = shutil.copyfileobj

    def publish_during_copy(reader: BinaryIO, writer: BinaryIO, length: int) -> None:
        next_generation.replace(target)
        copy(reader, writer, length)

    monkeypatch.setattr(shutil, "copyfileobj", publish_during_copy)
    with pytest.raises(OSError, match="changed"):
        push(("*",), remote=remote_from_url("hf://owner/repo"), src=local)
    hub[0].return_value.upload_folder.assert_not_called()
    with duckdb.connect(str(target), read_only=True) as conn:
        assert conn.execute("SELECT generation FROM records").fetchone() == (2,)


def test_overwrite_isolates_stale_wal_before_replacement(tmp_path: Path) -> None:
    import duckdb

    local, store = tmp_path / "local", tmp_path / "store"
    rel = "current.duckdb"
    for root, generation in ((local, 1), (store, 2)):
        root.mkdir()
        with duckdb.connect(str(root / rel)) as conn:
            conn.execute("CREATE TABLE records AS SELECT ? AS generation", [generation])
    _write(local, rel + ".wal", "stale WAL")
    assert pull(("*",), remote=LocalDirRemote(store), dest=local, overwrite=True).transferred == [
        rel
    ]
    assert not (local / (rel + ".wal")).exists()
    with duckdb.connect(str(local / rel), read_only=True) as conn:
        assert conn.execute("SELECT generation FROM records").fetchone() == (2,)


@pytest.mark.parametrize("mode", ["pull", "overwrite", "startup", "upload"])
def test_recovers_interrupted_wal_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    import duckdb
    from fastapi.testclient import TestClient

    from aequitas.api import deps
    from aequitas.api.app import create_app
    from aequitas.api.auth import db

    local, store = tmp_path / "local", tmp_path / "store"
    store.mkdir()
    rel = "aequitas.duckdb"
    target = local / rel
    target.mkdir(parents=True)
    quarantine = local / ".aequitas-sync-wal-interrupted" / f"{rel}.wal"
    _write(quarantine.parent, quarantine.name, "quarantined WAL")
    with duckdb.connect(str(store / rel)) as conn:
        conn.execute("CREATE TABLE records AS SELECT 57 AS id")

    if mode == "upload":
        assert push((rel,), remote=remote_from_url(local.as_uri()), src=store).transferred == [rel]
    elif mode != "startup":
        report = pull(
            (rel,), remote=LocalDirRemote(store), dest=local, overwrite=mode == "overwrite"
        )
        assert report.transferred == [rel]

    monkeypatch.setenv(datastore.ENV_DATA_DIR, str(local))
    monkeypatch.setenv("AEQUITAS_DB_PATH", str(target))
    monkeypatch.setattr(db, "get_pool", AsyncMock())
    monkeypatch.setattr(db, "run_migrations", AsyncMock())
    if mode == "startup":
        monkeypatch.setenv(datastore.ENV_DATA_REMOTE, store.as_uri())
    with TestClient(create_app()):
        reader = deps.resolve_country_db("england")
        assert reader is not None
        with closing(reader):
            assert reader.execute("SELECT id FROM records").fetchone() == (57,)

    assert target.is_file()
    assert not Path(f"{target}.wal").exists()
    assert quarantine.read_text() == "quarantined WAL"


@pytest.mark.parametrize("mode", ["pull", "file-upload"])
def test_warehouse_connections_close_before_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    import duckdb

    source, dest = tmp_path / "source", tmp_path / "dest"
    rel = "current.duckdb"
    target = dest / rel
    for root, generation in ((source, 2), (dest, 1)):
        root.mkdir()
        with duckdb.connect(str(root / rel)) as conn:
            conn.execute("CREATE TABLE records AS SELECT ? AS generation", [generation])

    connections = []
    replacements = []
    connect, replace = duckdb.connect, os.replace

    def track_connect(database: str, *, read_only: bool = False) -> duckdb.DuckDBPyConnection:
        conn = connect(database, read_only=read_only)
        connections.append(conn)
        return conn

    def replace_without_open_handles(src: Path, dst: Path) -> None:
        assert dst == target
        assert connections
        for conn in connections:
            with pytest.raises(duckdb.ConnectionException, match="already closed"):
                conn.execute("SELECT 1")
        replace(src, dst)
        replacements.append(dst)

    monkeypatch.setattr(duckdb, "connect", track_connect)
    monkeypatch.setattr(os, "replace", replace_without_open_handles)

    if mode == "pull":
        report = pull((rel,), remote=LocalDirRemote(source), dest=dest, overwrite=True)
    else:
        report = push((rel,), remote=remote_from_url(dest.as_uri()), src=source)
    assert report.transferred == [rel]
    assert replacements == [target]
    with connect(str(target), read_only=True) as reader:
        assert reader.execute("SELECT generation FROM records").fetchone() == (2,)
