#!/usr/bin/env python3
"""Derive per-stage durations from a pipeline log (loguru default format).

For git revs that predate ``aequitas.core.timing``. Output uses the same
JSON schema as ``StageTimer`` runs (``source`` = ``log_parse*``), so baseline
comparisons read one format.

Precedence, per log:
  1. ``Timing <country>/<stage>: wall 1.23s cpu ...``   exact, from StageTimer
  2. ``Stage '<name>' complete in 1.2s``                exact, England StageReport
  3. event markers (END-of-phase log lines, table below): no timer measured
     these stages, so each is ``untimed`` (``wall_s`` null). The gap since the
     previous marker is kept as ``gap_since_previous_marker_s`` for context
     only; it also covers work outside the named stage. Time after the last
     event is reported as an untimed ``tail`` (usually warehouse build).

Usage: parse_stage_times.py --country ireland --log run.log --out timings.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

TS_RE = re.compile(r"^(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d+)?)")
TIMING_RE = re.compile(r"Timing (\w+)/(\S+): wall ([\d.]+)s cpu ([\d.]+)s rss (\d+)MB")
STAGE_RE = re.compile(r"Stage '(\w+)' complete in ([\d.]+)s")

# (regex, stage-name template). Template may use {1} for the first capture group.
MARKERS: dict[str, list[tuple[str, str]]] = {
    "england": [(r"=== (\w+) complete ===", "{1}")],
    "ireland": [
        (r"Republic stops: ", "load_gtfs"),
        (r"TFI network: ", "load_stop_times+network"),
        (r"Loaded \d+ Small Area polygons|Using cached SA centroids", "load_sa_geometry"),
        (r"HP join on ", "load_population+deprivation"),
        (r"Ireland service bands: ", "build_areas+write_processed+warehouse+bands"),
    ],
    "netherlands": [
        (r"Buurt geometry: ", "load_geometry"),
        (r"SES-WOA join rate", "load_deprivation"),
        (r"OVapi per-stop service rows \((\w+)\)", "load_gtfs[{1}]"),
        (r"OVapi network \((\w+)\): \d+ agencies, HHI [\d.]+, \d+ routes$", "build_areas+write_processed+network[{1}]"),
        (r"NL n=", "pack_gate"),
    ],
    "france": [
        (r"F-EDI join rate", "load_geometry+deprivation"),
        (r"IRIS missing population", "load_population"),
        (r"NAP merge (\w+):", "load_gtfs[{1}]"),
        (r"NAP network \((\w+)\)", "build_areas+write_processed+network[{1}]"),
        (r"FR n=", "pack_gate"),
    ],
}


def _ts(line: str) -> datetime | None:
    m = TS_RE.match(line)
    if not m:
        return None
    return datetime.fromisoformat(m.group(1).replace(" ", "T"))


def _stage(country: str, stage: str, wall: float, source: str, **kw: object) -> dict:
    return {
        "country": country,
        "stage": stage,
        "wall_s": round(wall, 3),
        "cpu_s": kw.get("cpu_s"),
        "peak_rss_mb": kw.get("peak_rss_mb"),
        "rows_in": None,
        "rows_out": None,
        "ok": True,
        "source": source,
    }


def _untimed_stage(country: str, stage: str, gap_s: float, source: str) -> dict:
    """A marker-only stage: no timer line measured it, so ``wall_s`` is NULL, not the gap guess.

    The gap since the previous marker also covers work that belongs to no named stage, so it is kept
    apart as ``gap_since_previous_marker_s`` for context and never reported as the stage's duration.
    """
    out = _stage(country, stage, 0.0, source)
    out.update(wall_s=None, untimed=True, gap_since_previous_marker_s=round(gap_s, 3))
    return out


def parse(country: str, lines: list[str]) -> dict:
    stamped = [(t, ln) for ln in lines if (t := _ts(ln)) is not None]
    stages: list[dict] = []
    source = "log_parse_none"

    exact = [m for ln in lines if (m := TIMING_RE.search(ln))]
    if exact:
        source = "log_parse_timer"
        stages = [
            _stage(m.group(1), m.group(2), float(m.group(3)), source, cpu_s=float(m.group(4)), peak_rss_mb=float(m.group(5)))
            for m in exact
        ]
    else:
        reports = [m for ln in lines if (m := STAGE_RE.search(ln))]
        if reports:
            source = "log_parse_stage_report"
            stages = [_stage(country, m.group(1), float(m.group(2)), source) for m in reports]
        elif stamped and country in MARKERS:
            source = "log_parse_markers"
            compiled = [(re.compile(rx), tpl) for rx, tpl in MARKERS[country]]
            prev = stamped[0][0]
            for t, ln in stamped:
                for rx, tpl in compiled:
                    m = rx.search(ln)
                    if m:
                        name = tpl.replace("{1}", m.group(1)) if m.groups() else tpl
                        stages.append(_untimed_stage(country, name, (t - prev).total_seconds(), source))
                        prev = t
                        break
            tail = (stamped[-1][0] - prev).total_seconds()
            if stages and tail > 0:
                stages.append(_untimed_stage(country, "tail", tail, source))

    total = (stamped[-1][0] - stamped[0][0]).total_seconds() if len(stamped) > 1 else None
    return {
        "schema_version": 1,
        "country": country,
        "started_at": stamped[0][0].isoformat() if stamped else None,
        "total_wall_s": round(total, 3) if total is not None else None,
        "git": {"rev": None, "dirty": None},
        "machine": None,
        "data_dir": None,
        "parsed_from_log": True,
        "parse_source": source,
        "stages": stages,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--country", required=True, choices=sorted(MARKERS))
    ap.add_argument("--log", required=True, type=Path)
    ap.add_argument("--out", type=Path, help="default: stdout")
    args = ap.parse_args(argv)
    result = parse(args.country, args.log.read_text(encoding="utf-8", errors="replace").splitlines())
    text = json.dumps(result, indent=2)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
