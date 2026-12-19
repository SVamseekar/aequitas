"""Time the committed France pack build inside the Kaggle project venv."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sized
from concurrent.futures import Future
from contextlib import ExitStack
from functools import wraps
from pathlib import Path
from types import ModuleType, TracebackType

WAREHOUSE_NAME = "aequitas_france.duckdb"


def build_warehouse(out: Path, revision: str, scheme_opening_year: int | None = None) -> None:
    """Run in the locked project venv. Use HEAD's pipeline and renderer unchanged.

    ``scheme_opening_year`` lets the pack rebuild a scheme screen whose service pin
    differs from this run's service (FR-09a); the pin check still runs after it.
    """
    from aequitas.core import timing
    from aequitas.core.config import PipelineConfig
    from aequitas.core.datastore import data_dir
    from aequitas.france import pipeline, warehouse
    from aequitas.france.bands import write_france_bands

    country = "france"

    def instrument(stack: ExitStack, module: ModuleType, name: str, stage: str) -> None:
        original = getattr(module, name)

        @wraps(original)
        def timed(*args: object, **kwargs: object) -> object:
            with timing.StageTimer(country, stage):
                return original(*args, **kwargs)

        stack.callback(setattr, module, name, original)
        setattr(module, name, timed)

    class TimedSectionPool(warehouse.ProcessPoolExecutor):
        stage_timer: timing.StageTimer | None = None

        def submit(
            self, fn: Callable[..., object], areas: Sized, extras: dict[str, object],
        ) -> Future[object]:
            self.stage_timer = timing.StageTimer(
                country, f"fr6_sections[{extras['mode']}]", rows_in=len(areas),
            ).start()
            return super().submit(fn, areas, extras)

        def __exit__(
            self, exc_type: type[BaseException] | None, exc: BaseException | None,
            tb: TracebackType | None,
        ) -> None:
            try:
                super().__exit__(exc_type, exc, tb)
            finally:
                if self.stage_timer is not None:
                    self.stage_timer.stop(ok=exc_type is None)

    cfg = PipelineConfig()
    dest = out / WAREHOUSE_NAME
    with ExitStack() as stack, timing.run_timings(country):
        stack.callback(setattr, timing, "_git_info", timing._git_info)
        timing._git_info = lambda: {"rev": revision, "dirty": False}
        for module, name, stage in (
            (pipeline, "_load_aoms", "fr1_aoms"),
            (pipeline, "_load_access", "fr3_access"),
            (pipeline, "load_france_scheme_data", "fr6_appraisals"),
            (pipeline, "_join_access", "fr3_join_access"),
            (pipeline, "_attach_environment_sources", "fr6_environment"),
            (warehouse, "_write_rows", "fr6_write_sections"),
            (warehouse, "_write_mode_tables", "fr6_write_mode_tables"),
            (warehouse, "_write_provenance", "fr6_write_provenance"),
        ):
            instrument(stack, module, name, stage)
        stack.callback(setattr, warehouse, "ProcessPoolExecutor", warehouse.ProcessPoolExecutor)
        warehouse.ProcessPoolExecutor = TimedSectionPool
        with timing.StageTimer(country, "france_pack"):
            pipeline.run_france_pack(
                cfg, skip_download=True, dest=dest, scheme_opening_year=scheme_opening_year,
            )
        with timing.StageTimer(country, "france_bands_export"):
            (data_dir() / WAREHOUSE_NAME).symlink_to(dest)
            bands = write_france_bands(cfg)
            if bands is None:
                raise ValueError("France warehouse did not produce access bands")
            bands.replace(out / bands.name)


if __name__ == "__main__":
    year = sys.argv[3] if len(sys.argv) > 3 else ""
    build_warehouse(Path(sys.argv[1]), sys.argv[2], int(year) if year else None)
