"""Independent France metric plugins.

Each module exports a tuple of `SECTION_METRICS` and defines
`prepare(db, root, evidence)`. Prepare runs once on the reference connection
and can register temporary SQL relations and record its inputs in evidence.
A module without declarations is a helper. Name it in `HELPER_MODULES`;
any other module without `SECTION_METRICS` is skipped with a warning, so a
misspelled declaration cannot drop its checks silently.
"""

import logging
import pkgutil
from collections.abc import Iterator
from importlib import import_module
from types import ModuleType

logger = logging.getLogger(__name__)

HELPER_MODULES = frozenset({"a7", "a7_geometry", "on_demand"})


def metric_modules() -> Iterator[ModuleType]:
    modules = pkgutil.iter_modules(__path__, f"{__name__}.")
    for info in sorted(modules, key=lambda item: item.name):
        if info.ispkg:
            continue
        module = import_module(info.name)
        if hasattr(module, "SECTION_METRICS"):
            yield module
        elif info.name.rsplit(".", 1)[-1] not in HELPER_MODULES:
            logger.warning(
                "Skipped verify module %s: no SECTION_METRICS. Name helpers in HELPER_MODULES.",
                info.name,
            )
