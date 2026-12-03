"""Uniform per-stage timing for country pipelines.

Usage::

    with run_timings("ireland"):
        with StageTimer("ireland", "load_gtfs") as t:
            stops = load(...)
            t.rows_out = len(stops)

``run_timings`` collects every stage recorded inside it and writes one JSON
file to ``<data_dir>/logs/timings/<country>-<UTC timestamp>.json`` on exit
(also when the run raises). ``StageTimer`` outside a ``run_timings`` block
only logs. Timing never changes pipeline behaviour: write failures are
logged and swallowed.

``peak_rss_mb`` is the process-lifetime peak resident set size at stage end
(``ru_maxrss``), so it is monotone across stages.
"""

from __future__ import annotations

import contextvars
import json
import os
import platform
try:
    import resource
except ImportError:  # Windows
    resource = None
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from loguru import logger

SCHEMA_VERSION = 1

_current: contextvars.ContextVar["RunRecorder | None"] = contextvars.ContextVar(
    "aequitas_timing_run", default=None
)


def _peak_rss_mb() -> float:
    if resource is None:
        # Windows: peak working set from psutil (bytes)
        import psutil

        return round(psutil.Process().memory_info().peak_wset / (1024 * 1024), 1)
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # darwin reports bytes, linux reports KiB
    return round(rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024, 1)


def _git_info() -> dict:
    root = Path(__file__).resolve().parents[3]
    try:
        rev = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, timeout=10
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, timeout=10
            ).stdout.strip()
        )
        return {"rev": rev or None, "dirty": dirty}
    except Exception:  # noqa: BLE001
        return {"rev": None, "dirty": None}


def _machine_info() -> dict:
    mem_gb = None
    try:
        mem_gb = round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3, 1)
    except (ValueError, OSError, AttributeError):
        pass
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count": os.cpu_count(),
        "mem_gb": mem_gb,
        "python": platform.python_version(),
    }


@dataclass
class StageRecord:
    country: str
    stage: str
    wall_s: float
    cpu_s: float | None = None
    peak_rss_mb: float | None = None
    rows_in: int | None = None
    rows_out: int | None = None
    ok: bool = True
    source: str = "stage_timer"


@dataclass
class RunRecorder:
    country: str
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    stages: list[StageRecord] = field(default_factory=list)
    _t0: float = field(default_factory=time.perf_counter)

    def to_dict(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "country": self.country,
            "started_at": self.started_at,
            "total_wall_s": round(time.perf_counter() - self._t0, 3),
            "git": _git_info(),
            "machine": _machine_info(),
            "data_dir": os.environ.get("AEQUITAS_DATA_DIR") or None,
            "stages": [asdict(s) for s in self.stages],
        }


def timings_dir() -> Path:
    from aequitas.core.datastore import data_dir

    return data_dir() / "logs" / "timings"


def record_stage(
    country: str,
    stage: str,
    wall_s: float,
    *,
    source: str = "stage_timer",
    **extra: object,
) -> None:
    """Append a stage to the active run, if any."""
    rec = _current.get()
    if rec is None:
        return
    rec.stages.append(StageRecord(country=country, stage=stage, wall_s=round(wall_s, 3), source=source, **extra))  # type: ignore[arg-type]


class StageTimer:
    """Context manager timing one logical stage."""

    def __init__(
        self,
        country: str,
        stage: str,
        *,
        rows_in: int | None = None,
        rows_out: int | None = None,
    ) -> None:
        self.country = country
        self.stage = stage
        self.rows_in = rows_in
        self.rows_out = rows_out
        self.wall_s = 0.0
        self.cpu_s = 0.0

    def __enter__(self) -> "StageTimer":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop(ok=exc_type is None)

    def start(self) -> "StageTimer":
        """Begin timing. Pair with ``stop()`` where a ``with`` block would force a large re-indent."""
        self._w0 = time.perf_counter()
        self._c0 = time.process_time()
        return self

    def stop(self, *, ok: bool = True) -> None:
        self.wall_s = time.perf_counter() - self._w0
        self.cpu_s = time.process_time() - self._c0
        peak = _peak_rss_mb()
        logger.info(
            "Timing {}/{}: wall {:.2f}s cpu {:.2f}s rss {:.0f}MB",
            self.country, self.stage, self.wall_s, self.cpu_s, peak,
        )
        record_stage(
            self.country,
            self.stage,
            self.wall_s,
            cpu_s=round(self.cpu_s, 3),
            peak_rss_mb=peak,
            rows_in=self.rows_in,
            rows_out=self.rows_out,
            ok=ok,
        )


@contextmanager
def run_timings(country: str) -> Iterator[RunRecorder]:
    """Collect stages for one run; write the JSON on exit. Nested use reuses the outer run."""
    outer = _current.get()
    if outer is not None:
        yield outer
        return
    rec = RunRecorder(country=country)
    token = _current.set(rec)
    try:
        yield rec
    finally:
        _current.reset(token)
        try:
            out_dir = timings_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            path = out_dir / f"{country}-{stamp}.json"
            path.write_text(json.dumps(rec.to_dict(), indent=2), encoding="utf-8")
            logger.info("Timing JSON: {}", path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Timing JSON not written: {}", exc)
