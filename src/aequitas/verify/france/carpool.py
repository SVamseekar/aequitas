"""Carpool (covoiturage) routes in a French GTFS feed, by the verifier's own rule.

Spec: docs/plan/research/20261210-fr-carpool.md (task FR-07b/FR-07d). GTFS has no carpool
route_type, so publishers file these lines as bus (3) or a private code. A route is carpool
when its routes.txt ``route_desc`` contains "ligne de covoiturage" or "lignes de covoiturage",
or when its agency's ``agency_name`` contains "covoit" (both case-insensitive). The agency is
found by ``agency_id``, or is the only agency of the feed. Route and stop names are not
evidence: BlaBlaCar Bus names stops "Carpooling Stop" and stays bus.

Every France verifier reader removes these routes from bus and all modes.
"""

import csv
import io
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from zipfile import ZipFile

import duckdb

# Word boundaries as in the spec (docs/plan/research/20261210-fr-carpool.md).
DESCRIPTION = re.compile(r"\blignes? de covoiturage\b", re.IGNORECASE)
AGENCY = re.compile(r"\bcovoit", re.IGNORECASE)
TABLE = "verify_fr_carpool_routes"

type Row = Mapping[str, str | None]


def _text(row: Row, key: str) -> str:
    return (row.get(key) or "").strip()


def carpool_route_ids(routes: Iterable[Row], agencies: Iterable[Row]) -> frozenset[str]:
    """route_ids that the rule marks carpool."""
    agency_rows = list(agencies)
    names = {_text(a, "agency_id"): _text(a, "agency_name") for a in agency_rows}
    only = _text(agency_rows[0], "agency_name") if len(agency_rows) == 1 else None
    carpool = set()
    for route in routes:
        route_id = _text(route, "route_id")
        if not route_id:
            continue
        agency = names.get(_text(route, "agency_id"), only)
        if DESCRIPTION.search(_text(route, "route_desc")) or (
            agency is not None and AGENCY.search(agency) is not None
        ):
            carpool.add(route_id)
    return frozenset(carpool)


def _rows(archive: ZipFile, name: str) -> list[dict[str, str]]:
    members = {
        Path(n).name.lower(): n for n in archive.namelist() if not n.startswith("__MACOSX/")
    }
    if name not in members:
        return []
    with archive.open(members[name]) as fh:
        text = io.TextIOWrapper(fh, encoding="utf-8-sig", errors="replace", newline="")
        return [
            {k.strip(): (v or "").strip() for k, v in row.items() if k}
            for row in csv.DictReader(text)
        ]


def carpool_routes_in_archive(archive: ZipFile) -> frozenset[str]:
    """Carpool route_ids of an open GTFS zip (routes.txt and agency.txt)."""
    return carpool_route_ids(_rows(archive, "routes.txt"), _rows(archive, "agency.txt"))


def register(db: duckdb.DuckDBPyConnection, archive: ZipFile) -> frozenset[str]:
    """Write the archive's carpool route_ids to temp table TABLE (one route_id column)."""
    ids = carpool_routes_in_archive(archive)
    db.execute(f"CREATE OR REPLACE TEMP TABLE {TABLE} (route_id VARCHAR)")
    if ids:
        db.executemany(f"INSERT INTO {TABLE} VALUES (?)", [[i] for i in sorted(ids)])
    return ids


def without_carpool_sql(query: str) -> str:
    """Wrap a routes query so carpool routes get a NULL route_type, outside every mode."""
    return (
        "SELECT * REPLACE (CASE WHEN route_id IN (SELECT route_id FROM "
        f"{TABLE}) THEN NULL ELSE route_type END AS route_type) FROM ({query})"
    )
