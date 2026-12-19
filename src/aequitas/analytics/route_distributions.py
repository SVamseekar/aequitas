"""Route-length and stops-per-route histograms from one country's GTFS.

Length uses ``shape_dist_traveled`` when ``shapes.txt`` is present. A missing
shapes file is an omit sentence. Stop counts still ship from ``stop_times``.
"""

from __future__ import annotations

from zipfile import ZipFile

from aequitas.core.gtfs_tables import feed_tables

LENGTH_OMIT = (
    "Route shapes are not in this GTFS pack, so the route-length distribution is omitted."
)
STOPS_OMIT = "Stops-per-route list not persisted."

_STOP_EDGES = (5, 10, 20, 40, 80, 10_000)
_STOP_LABELS = ("1–4", "5–9", "10–19", "20–39", "40–79", "80+")
_LENGTH_EDGES = (5, 10, 20, 40, 80, 10_000)
_LENGTH_LABELS = ("0–5 km", "5–10 km", "10–20 km", "20–40 km", "40–80 km", "80+ km")


def histogram_chart(
    values: list[float] | None,
    *,
    title: str,
    unit: str,
    kind: str,
    empty_reason: str,
) -> dict:
    """Bin *values*. Empty input is a histogram with a sentence, never zero-filled bins."""
    if not values:
        return {
            "type": "histogram",
            "title": title,
            "unit": unit,
            "data": [],
            "bins": [],
            "n": 0,
            "empty_reason": empty_reason,
        }
    edges = _LENGTH_EDGES if kind == "length" else _STOP_EDGES
    labels = _LENGTH_LABELS if kind == "length" else _STOP_LABELS
    counts = [0] * len(labels)
    for raw in values:
        v = float(raw)
        for i, hi in enumerate(edges):
            if v < hi or (i == len(edges) - 1):
                counts[i] += 1
                break
    data = [{"label": lab, "value": n} for lab, n in zip(labels, counts) if n > 0]
    return {
        "type": "histogram",
        "title": title,
        "unit": unit,
        "data": data,
        "bins": data,
        "n": len(values),
    }


def network_charts(
    extras: dict,
    *,
    place: str,
    length_title: str,
    stops_title: str,
) -> tuple[dict, dict]:
    lengths = extras.get("route_length_km")
    stops = extras.get("stops_per_route") or []
    c1 = histogram_chart(
        list(lengths) if lengths else None,
        title=length_title.format(place=place),
        unit="km",
        kind="length",
        empty_reason=LENGTH_OMIT,
    )
    c2 = histogram_chart(
        [float(v) for v in stops] if stops else None,
        title=stops_title.format(place=place),
        unit="stops",
        kind="stops",
        empty_reason=STOPS_OMIT,
    )
    return c1, c2


def scan_zip_route_stats(
    zf: ZipFile,
    names: dict[str, str],
    route_ids: set[str],
    *,
    id_prefix: str,
) -> tuple[list[int], list[float] | None]:
    """Unique stops per prefixed route id, plus km lengths when shapes exist.

    ``id_prefix`` is the feed dataset id (France NAP zip stem). It keeps
    colliding ``route_id`` values from different feeds apart.
    """
    if "trips.txt" not in names or "stop_times.txt" not in names or not route_ids:
        return [], None
    with feed_tables(zf) as store:
        store.text_table(zf, names["trips.txt"])
        db = store.db
        # A prefix is constant within this feed, hence ordering and grouping by
        # route_id here is identical to ordering and grouping by the prefixed key.
        db.execute("""
            CREATE OR REPLACE TEMP TABLE network_trips AS
            SELECT * FROM trips WHERE route_id IN (SELECT unnest(?))
        """, [sorted(route_ids)])
        if not db.execute("SELECT EXISTS (SELECT 1 FROM network_trips)").fetchone()[0]:
            return [], ([] if "shapes.txt" in names else None)
        store.stop_times(zf, names["stop_times.txt"])
        # Preserve the published list order: routes first encountered in the
        # same legacy 400k-row batch were emitted in route-key order.
        stops = [row[0] for row in db.execute("""
            SELECT count(DISTINCT s.stop_id)
            FROM stop_times s JOIN network_trips t USING (trip_id)
            GROUP BY t.route_id ORDER BY min(s.row_id) // 400000, t.route_id
        """).fetchall()]
        if "shapes.txt" not in names or "shape_id" not in db.table("trips").columns:
            return stops, None
        store.shape_distances(zf, names["shapes.txt"])
        lengths = [row[0] for row in db.execute("""
            SELECT max(metres) / 1000.0 FROM network_trips
            JOIN shape_distances USING (shape_id)
            GROUP BY route_id HAVING max(metres) > 0 ORDER BY route_id
        """).fetchall()]
        return stops, lengths or None
