"""Resolve Aequitas data paths and optionally sync them with a remote store.

Configuration (environment variables):

``AEQUITAS_DATA_DIR``
    Local working copy of the data. Default ``<project_root>/data``.
    Code always reads and writes here.

``AEQUITAS_DATA_REMOTE``
    Optional durable store the local copy syncs with. Empty = local only
    (the behaviour before this module existed). Supported forms:

    - ``hf://datasets/<owner>/<repo>`` (optionally ``@<revision>``)
    - ``file:///abs/path`` — a plain directory (tests, mounted buckets)

    Add a new backend by implementing :class:`Remote` and registering it in
    :func:`remote_from_url`. No caller changes.

``AEQUITAS_DATA_STARTUP_TIMEOUT``
    Overall API startup sync budget in seconds (default 30).

Runtime reads stay local, so a remote never sits in a request path: the
API fetches configured runtime files at startup, then serves from disk.
"""

from __future__ import annotations

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt
import fnmatch
import os
import shutil
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir, mkdtemp
from threading import Event
from typing import Protocol

from loguru import logger

PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent.parent.parent

ENV_DATA_DIR = "AEQUITAS_DATA_DIR"
ENV_DATA_REMOTE = "AEQUITAS_DATA_REMOTE"

_STAGING_PREFIX = ".aequitas-sync-"

# Never synced: partial writes, Hub metadata, runtime state and logs.
EXCLUDE: tuple[str, ...] = (
    "*.tmp",
    "*.wal",
    "*.lock",
    "logs/*",
    "*.DS_Store",
)

# Named sets of files. Patterns are relative to the data dir (fnmatch, ``*``
# crosses ``/``).
PROFILES: dict[str, tuple[str, ...]] = {
    # Everything the API reads at runtime: warehouses, FAISS, processed
    # tables, packs, ops rollups. Excludes raw inputs and old backups.
    "app": (
        "*.duckdb",
        "faiss_index.bin",
        "faiss_metadata.json",
        "*/faiss_index.bin",
        "*/faiss_metadata.json",
        "processed/*",
        "audit/*",
        "packs/*",
        "ops/*",
        "models/*",
        "refresh_state*.json",
    ),
    "raw": ("raw/*",),
    "all": ("*",),
}


def data_dir(project_root: Path | None = None) -> Path:
    """Local data directory.

    ``AEQUITAS_DATA_DIR`` wins. Otherwise ``<project_root>/data``, where
    ``project_root`` defaults to the repository root. Passing a
    ``project_root`` keeps test fixtures that build a fake tree working.
    """
    override = os.environ.get(ENV_DATA_DIR, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (project_root or PROJECT_ROOT) / "data"


def data_path(*parts: str | Path, project_root: Path | None = None) -> Path:
    """Path under the local data dir. Does not fetch anything."""
    return data_dir(project_root).joinpath(*parts)


def _excluded(rel: str) -> bool:
    parts = Path(rel).parts
    return (
        ".cache" in parts
        or ".git" in parts
        or any(part.startswith(_STAGING_PREFIX) for part in parts)
        or fnmatch.fnmatchcase(Path(rel).name, "chat_rate_limit.sqlite*")
        or any(fnmatch.fnmatchcase(rel, pat) for pat in EXCLUDE)
    )


def matches(rel: str, patterns: tuple[str, ...] | list[str]) -> bool:
    return not _excluded(rel) and any(fnmatch.fnmatchcase(rel, pat) for pat in patterns)


def profile_patterns(profile: str) -> tuple[str, ...]:
    try:
        return PROFILES[profile]
    except KeyError:
        raise ValueError(f"Unknown data profile {profile!r}; known: {sorted(PROFILES)}") from None


# ── Remote backends ──────────────────────────────────────────────────────────


class Remote(Protocol):
    """A durable copy of the data dir. Paths are POSIX, relative to its root."""

    url: str

    def list_files(self) -> list[str]: ...

    def download(
        self, paths: list[str], staging: Path, *, missing_ok: bool, cancelled: Event
    ) -> list[str]: ...

    def upload(self, staging: Path, rel_paths: list[str], message: str) -> None: ...


def _sync_path(root: Path, rel: str) -> Path:
    path = Path(rel)
    target = root / path
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or not target.resolve().is_relative_to(root.resolve())
    ):
        raise ValueError("Sync path must stay inside its data directory")
    return target


@contextmanager
def _directory_lock(root: Path) -> Iterator[None]:
    """The directory inode is a stable inter-process lock, even after a crash."""
    root.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        # Windows cannot open a directory; lock one byte of a sidecar file instead.
        fd = os.open(root / ".sync.lock", os.O_RDWR | os.O_CREAT)
        try:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)
        return
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _quarantine_wal(wal: Path) -> None:
    quarantine = Path(mkdtemp(dir=wal.parent, prefix=_STAGING_PREFIX + "wal-"))
    wal.rename(quarantine / wal.name)


def _publish(source: Path, target: Path, *, warehouse: bool, overwrite: bool) -> bool:
    """Publish complete bytes while the caller holds the destination sync lock."""
    if warehouse:
        wal = Path(f"{target}.wal")
        # A killed sync may have left an empty reservation. Reuse it until
        # any remaining orphan WAL has been moved away from the live path.
        reserved = target.is_dir() and not target.is_symlink() and not any(target.iterdir())
        if not reserved and wal.exists():
            # Reserve the missing name while moving its orphan WAL. Both DuckDB
            # creation and a pipeline rename fail against a directory.
            try:
                target.mkdir()
            except FileExistsError:
                if not overwrite:
                    return False
            else:
                reserved = True
        if reserved:
            if wal.exists():
                _quarantine_wal(wal)
            target.rmdir()

    # Even an explicit refresh has to claim a previously missing DB exclusively:
    # a new writer may have created it and its WAL during the download.
    if not overwrite or warehouse:
        try:
            os.link(source, target)
            return True
        except FileExistsError:
            if not overwrite:
                return False

    if warehouse:
        # Drain the old database's WAL before changing the inode behind its name.
        # A writer in another process causes DuckDB to refuse this operation.
        with _checkpoint(source):
            pass
        with _checkpoint(target, replacing=True) as checkpointed:
            pass
        # DuckDB must close both files before they can be renamed on Windows.
        current = target.stat()
        if (
            not os.path.samestat(checkpointed, current)
            or checkpointed.st_mtime_ns != current.st_mtime_ns
            or checkpointed.st_ctime_ns != current.st_ctime_ns
            or wal.exists()
        ):
            raise OSError("Warehouse changed after checkpoint")
    source.replace(target)
    return True


def _install(
    source: Path, target: Path, *, warehouse: bool, overwrite: bool, cancelled: Event | None = None
) -> bool:
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.stat().st_dev == target.parent.stat().st_dev:
        return _publish(source, target, warehouse=warehouse, overwrite=overwrite)
    # Explicit paths (or nested mounts) can live on a different filesystem.
    with TemporaryDirectory(dir=target.parent, prefix=_STAGING_PREFIX) as tmp:
        staged = Path(tmp) / "file"
        shutil.copyfile(source, staged)
        if cancelled and cancelled.is_set():
            return False
        return _publish(staged, target, warehouse=warehouse, overwrite=overwrite)


@contextmanager
def _checkpoint(path: Path, *, replacing: bool = False) -> Iterator[os.stat_result]:
    import duckdb

    # ATTACH in a private instance also refuses an active connection in this
    # process. connect(path) would silently share that writer's instance.
    identity = path.stat()
    literal = str(path.resolve()).replace("'", "''")
    with closing(duckdb.connect(":memory:")) as conn:
        conn.execute(f"ATTACH '{literal}' AS snapshot_db (READ_WRITE)")
        conn.execute("CHECKPOINT snapshot_db")
        checkpointed = path.stat()
        if not os.path.samestat(identity, checkpointed):
            raise OSError("Warehouse changed during checkpoint")
        wal = Path(f"{path}.wal")
        if wal.exists():
            if not replacing:
                raise OSError("Warehouse has an outstanding WAL after checkpoint")
            # DuckDB can ignore a truncated WAL. After a successful exclusive
            # checkpoint keep that remnant away from the incoming generation.
            _quarantine_wal(wal)
        yield checkpointed


def _snapshot(source: Path, target: Path, *, warehouse: bool) -> None:
    """Copy one generation. Refuse an in-place write or rename during the copy."""
    target.parent.mkdir(parents=True, exist_ok=True)
    identity = source.stat()
    guard = _checkpoint(source) if warehouse else nullcontext()
    with guard, source.open("rb") as reader:
        before = os.fstat(reader.fileno())
        with target.open("xb") as writer:
            shutil.copyfileobj(reader, writer, length=1024 * 1024)
        after = source.stat()
        if (
            not os.path.samestat(identity, before)
            or not os.path.samestat(before, after)
            or before.st_ctime_ns != after.st_ctime_ns
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != after.st_size
        ):
            raise OSError("Source changed during data snapshot")


@dataclass
class LocalDirRemote:
    """A plain directory used as the remote (tests, mounted buckets)."""

    root: Path
    url: str = ""

    def list_files(self) -> list[str]:
        return _local_files(self.root)

    def download(
        self, paths: list[str], staging: Path, *, missing_ok: bool, cancelled: Event
    ) -> list[str]:
        found = []
        for rel in paths:
            if cancelled.is_set():
                break
            source = _sync_path(self.root, rel)
            if missing_ok and not source.is_file():
                continue
            target = _sync_path(staging, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            found.append(rel)
        return found

    def upload(self, staging: Path, rel_paths: list[str], message: str) -> None:
        with _directory_lock(self.root):
            for rel in rel_paths:
                _install(
                    _sync_path(staging, rel),
                    _sync_path(self.root, rel),
                    warehouse=rel.endswith(".duckdb"),
                    overwrite=True,
                )


def _hf_token() -> str | bool:
    from huggingface_hub import constants

    if constants.HF_HUB_DISABLE_IMPLICIT_TOKEN:
        return False
    token = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if not token:
        with suppress(FileNotFoundError):
            token = Path(constants.HF_TOKEN_PATH).read_text().strip()
    return token or False


class _HubError(RuntimeError):
    """An SDK failure with a message safe to display."""


@contextmanager
def _hub_operation(action: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        # SDK errors can include response bodies and request URLs.
        raise _HubError(f"Hugging Face {action} failed ({type(exc).__name__})") from None


def _literal_patterns(paths: list[str]) -> list[str]:
    """Pass selected paths through Hub APIs that expect glob patterns."""
    escape = str.maketrans({"*": "[*]", "?": "[?]", "[": "[[]"})
    return [path.translate(escape) for path in paths]


@dataclass
class HuggingFaceRemote:
    """A Hugging Face repo (dataset by default). Auth: ``HF_TOKEN`` or ``hf auth login``."""

    repo_id: str
    repo_type: str = "dataset"
    revision: str | None = None
    url: str = ""

    def list_files(self) -> list[str]:
        from huggingface_hub import HfApi

        with _hub_operation("listing"):
            files = HfApi(token=_hf_token()).list_repo_files(
                self.repo_id, repo_type=self.repo_type, revision=self.revision
            )
        return sorted(f for f in files if f != ".gitattributes")

    def download(
        self, paths: list[str], staging: Path, *, missing_ok: bool, cancelled: Event
    ) -> list[str]:
        from huggingface_hub import HfApi, RepoFile, hf_hub_download

        with _hub_operation("download"):
            token = _hf_token()
            api = HfApi(token=token)
            # Pin all files to one commit, without asking for a full repository tree.
            revision = api.repo_info(
                self.repo_id, repo_type=self.repo_type, revision=self.revision, expand=["sha"]
            ).sha
            if not revision:
                raise _HubError("Missing Hub revision")
            if cancelled.is_set():
                return []
            if missing_ok:
                entries = api.get_paths_info(
                    self.repo_id, paths, repo_type=self.repo_type, revision=revision
                )
                available = {entry.path for entry in entries if isinstance(entry, RepoFile)}
                paths = [rel for rel in paths if rel in available]
            for rel in paths:
                if cancelled.is_set():
                    return []
                hf_hub_download(
                    repo_id=self.repo_id,
                    repo_type=self.repo_type,
                    revision=revision,
                    filename=rel,
                    local_dir=staging,
                    token=token,
                )
        return paths

    def upload(self, staging: Path, rel_paths: list[str], message: str) -> None:
        if not rel_paths:
            return
        from huggingface_hub import HfApi

        for rel in rel_paths:
            _sync_path(staging, rel)
        with _hub_operation("upload"):
            HfApi(token=_hf_token()).upload_folder(
                repo_id=self.repo_id,
                repo_type=self.repo_type,
                revision=self.revision,
                folder_path=staging,
                allow_patterns=_literal_patterns(rel_paths),
                commit_message=message,
            )


def remote_from_url(url: str) -> Remote:
    """Build a backend from a URL. Raise on unknown schemes — never guess."""
    url = url.strip()
    if url.startswith("hf://"):
        rest = url[len("hf://") :]
        revision: str | None = None
        if "@" in rest:
            rest, revision = rest.split("@", 1)
        parts = rest.strip("/").split("/")
        kinds = {"datasets": "dataset", "models": "model", "spaces": "space"}
        if len(parts) == 3 and parts[0] in kinds:
            repo_type, repo_id = kinds[parts[0]], f"{parts[1]}/{parts[2]}"
        elif len(parts) == 2:
            repo_type, repo_id = "dataset", f"{parts[0]}/{parts[1]}"
        else:
            raise ValueError("Invalid Hugging Face remote; use hf://datasets/<owner>/<repo>")
        return HuggingFaceRemote(repo_id=repo_id, repo_type=repo_type, revision=revision, url=url)
    if url.startswith("file://"):
        return LocalDirRemote(root=Path(url[len("file://") :]).expanduser(), url=url)
    raise ValueError("Unsupported data remote; use hf:// or file://")


def get_remote() -> Remote | None:
    """The configured remote, or ``None`` when running local-only."""
    url = os.environ.get(ENV_DATA_REMOTE, "").strip()
    return remote_from_url(url) if url else None


# ── Sync operations ──────────────────────────────────────────────────────────


@dataclass
class SyncReport:
    remote: str
    matched: int
    transferred: list[str]

    def log(self, verb: str) -> None:
        logger.info(
            "Data {}: {} of {} matching files",
            verb,
            len(self.transferred),
            self.matched,
        )


def _local_files(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def pull(
    patterns: tuple[str, ...] | list[str],
    *,
    remote: Remote | None = None,
    dest: Path | None = None,
    overwrite: bool = False,
) -> SyncReport:
    """Copy matching remote files into the local data dir.

    By default only files missing locally are fetched, so a warm cache costs
    one listing call.
    """
    remote = remote or get_remote()
    if remote is None:
        raise RuntimeError(f"No data remote configured; set {ENV_DATA_REMOTE}")
    dest = dest or data_dir()
    with _directory_lock(dest):
        wanted = {
            rel: _sync_path(dest, rel) for rel in remote.list_files() if matches(rel, patterns)
        }
        report = _pull_targets(remote, dest, wanted, overwrite=overwrite)
    report.log("pull")
    return report


def _pull_targets(
    remote: Remote,
    root: Path,
    targets: dict[str, Path],
    *,
    overwrite: bool = False,
    missing_ok: bool = False,
    cancelled: Event | None = None,
) -> SyncReport:
    todo = [rel for rel, target in targets.items() if overwrite or not target.is_file()]
    installed = []
    cancelled = cancelled or Event()
    if todo and not cancelled.is_set():
        with TemporaryDirectory(dir=root, prefix=_STAGING_PREFIX) as tmp:
            staging = Path(tmp)
            found = remote.download(todo, staging, missing_ok=missing_ok, cancelled=cancelled)
            if not all(_sync_path(staging, rel).is_file() for rel in found):
                raise OSError("Download is missing requested files")
            for rel in found:
                if cancelled.is_set():
                    break
                if _install(
                    _sync_path(staging, rel),
                    targets[rel],
                    warehouse=rel.endswith(".duckdb"),
                    overwrite=overwrite,
                    cancelled=cancelled,
                ):
                    installed.append(rel)
    return SyncReport(remote=remote.url, matched=len(targets), transferred=installed)


def push(
    patterns: tuple[str, ...] | list[str],
    *,
    remote: Remote | None = None,
    src: Path | None = None,
    message: str = "data: sync from aequitas",
) -> SyncReport:
    """Upload matching local files to the remote. Excluded files never leave."""
    remote = remote or get_remote()
    if remote is None:
        raise RuntimeError(f"No data remote configured; set {ENV_DATA_REMOTE}")
    src = src or data_dir()
    todo = [rel for rel in _local_files(src) if matches(rel, patterns)]
    if todo:
        scratch = Path(gettempdir()).resolve()
        if scratch.is_relative_to(src.resolve()):
            scratch = src.resolve().parent
        with TemporaryDirectory(dir=scratch, prefix=_STAGING_PREFIX) as tmp:
            staging = Path(tmp)
            for rel in todo:
                _snapshot(_sync_path(src, rel), staging / rel, warehouse=rel.endswith(".duckdb"))
            remote.upload(staging, todo, message)
    report = SyncReport(remote=remote.url, matched=len(todo), transferred=todo)
    report.log("push")
    return report


def ensure_profile(
    profile: str,
    *,
    targets: dict[str, Path] | None = None,
    cancelled: Event | None = None,
) -> SyncReport | None:
    """Fill missing local files for ``profile`` from the remote, if one is set.

    Local-only setups return ``None`` and change nothing. A remote failure is
    logged and swallowed: the caller still has whatever is on disk, and its
    own "file not found" handling stays in charge.
    """
    try:
        remote = get_remote()
        if remote is None:
            return None
        if targets is None:
            return pull(profile_patterns(profile), remote=remote)
        if all(target.is_file() for target in targets.values()):
            return SyncReport(remote.url, len(targets), [])
        root = data_dir(Path("."))
        with _directory_lock(root):
            return _pull_targets(remote, root, targets, missing_ok=True, cancelled=cancelled)
    except Exception as exc:  # network, auth, missing repo
        detail = str(exc) if isinstance(exc, _HubError) else type(exc).__name__
        logger.error("Data pull for profile {!r} failed: {}", profile, detail)
        return None
