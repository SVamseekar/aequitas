"""JSON values shared by warehouse writers and readers of historical packs."""

from __future__ import annotations

import json
import math
from typing import Any

import pandas as pd


def json_values(value: Any) -> Any:
    """Convert missing scalars in a section payload to JSON null."""
    if isinstance(value, dict):
        return {key: json_values(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_values(item) for item in value]
    if value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def read_json_values(value: Any) -> Any:
    """Read DuckDB JSON, including legacy payloads with non-finite numbers."""
    if isinstance(value, str):
        return json.loads(value, parse_constant=lambda _: None)
    return json_values(value)
