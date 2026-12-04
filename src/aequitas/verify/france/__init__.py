"""Independent France metric plugins.

Each module exports a tuple of `SECTION_METRICS` and defines
`prepare(db, root, evidence)`. Prepare runs once on the reference connection
and can register temporary SQL relations and record its inputs in evidence.
Modules without declarations are helpers.
"""

import pkgutil
from collections.abc import Iterator
from importlib import import_module
from types import ModuleType


def metric_modules() -> Iterator[ModuleType]:
    modules = pkgutil.iter_modules(__path__, f"{__name__}.")
    for info in sorted(modules, key=lambda item: item.name):
        if info.ispkg:
            continue
        module = import_module(info.name)
        if hasattr(module, "SECTION_METRICS"):
            yield module
