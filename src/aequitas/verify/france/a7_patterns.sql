-- A7 counts actual departures, including runs expanded from frequency windows.
-- A publisher's within-feed multiplicity is preserved, as in area_stops.sql.
CREATE TEMP TABLE a7_patterns AS
WITH publisher_sizes AS (
    SELECT mode, feed, count(*) AS size FROM area_active_trips GROUP BY ALL
), copies AS (
    SELECT r.*, p.size,
           count(*) OVER (PARTITION BY r.mode, r.feed, r.signature) AS copies,
           row_number() OVER (
               PARTITION BY r.mode, r.feed, r.signature ORDER BY r.trip_id, r.start_seconds
           ) AS occurrence
    FROM a7_runs r JOIN publisher_sizes p USING (mode, feed)
), publishers AS (
    SELECT mode, signature, feed, size, max(copies) AS copies
    FROM copies WHERE signature IS NOT NULL GROUP BY ALL
), prior AS (
    SELECT mode, signature, feed, max(copies) OVER (
        PARTITION BY mode, signature ORDER BY size, regexp_replace(feed, '\.zip$', '')
        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
    ) AS copies
    FROM publishers
), duplicates AS (
    SELECT r.mode, r.feed, r.trip_id, r.start_seconds, r.occurrence
    FROM copies r JOIN prior p USING (mode, signature, feed)
    WHERE (r.mode = 'bus' OR NOT r.is_bus) AND r.occurrence <= p.copies
    UNION ALL
    SELECT 'all', r.feed, r.trip_id, r.start_seconds, r.occurrence
    FROM copies r JOIN prior p USING (mode, signature, feed)
    WHERE r.mode = 'bus' AND r.occurrence <= p.copies
), weights AS (
    SELECT r.mode, r.feed, r.trip_id, count(*) AS runs
    FROM copies r ANTI JOIN duplicates d ON r.mode = d.mode AND r.feed = d.feed
      AND r.trip_id = d.trip_id AND r.start_seconds IS NOT DISTINCT FROM d.start_seconds
      AND r.occurrence = d.occurrence
    GROUP BY ALL
), variants AS (
    SELECT w.mode, t.feed, t.route_id, t.route_type, t.agency_id, t.short_name,
           t.long_name, t.description, t.stops, t.pickup, t.shape_id,
           t.sequences_valid, t.distances, t.arrivals, t.departures, sum(w.runs)::BIGINT AS runs
    FROM weights w JOIN a7_trip_geometry t USING (feed, trip_id)
    GROUP BY ALL
)
SELECT dense_rank() OVER (ORDER BY feed, route_id, stops, pickup) AS pattern,
       *, sum(runs) OVER (PARTITION BY mode, feed, route_id, stops, pickup)::BIGINT AS weekday_runs
FROM variants;

DROP TABLE a7_runs;
DROP TABLE a7_trip_geometry;
