-- Each observation is scoped by mode. Trips copied across publishers on the
-- same reference date are reconciled before the stop counts are aggregated.
CREATE TEMP TABLE area_stops AS
WITH date_status AS (
    SELECT mode, feed, kind, day, national_day FROM area_feed_dates
    WHERE day IS NOT NULL
), trip_days AS (
    SELECT t.mode, t.feed, t.trip_id, t.signature, d.kind
    FROM area_active_trips t JOIN date_status d USING (mode, feed)
    WHERE t.signature IS NOT NULL AND d.day = d.national_day
      AND ((d.kind = 'weekday' AND t.weekday) OR (d.kind = 'saturday' AND t.saturday) OR (d.kind = 'sunday' AND t.sunday))
      AND NOT (t.mode = 'all' AND d.kind = 'weekday' AND t.is_bus)
), feed_sizes AS (
    -- Count active trips across all reference days, before clipping any stops.
    SELECT mode, feed, count(*) AS size FROM area_active_trips GROUP BY mode, feed
), multiplicities AS (
    SELECT t.mode, t.kind, t.signature, t.feed, f.size, count(*) AS n
    FROM trip_days t JOIN feed_sizes f USING (mode, feed) GROUP BY ALL
), previous_feeds AS (
    SELECT *, max(n) OVER (PARTITION BY mode, kind, signature
             ORDER BY size, regexp_replace(feed, '\.zip$', '')
             ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prior
    FROM multiplicities
), mode_duplicates AS (
    SELECT t.mode, t.kind, t.feed, t.trip_id
    FROM trip_days t JOIN previous_feeds p USING (mode, kind, signature, feed)
    QUALIFY row_number() OVER (PARTITION BY t.mode, t.kind, t.signature, t.feed
                              ORDER BY t.trip_id) <= p.prior
), duplicates AS (
    SELECT mode, kind, feed, trip_id FROM mode_duplicates
    UNION ALL
    -- The shared weekday uses the same bus trip owners in both modes.
    SELECT 'all', kind, feed, trip_id FROM mode_duplicates
    WHERE mode = 'bus' AND kind = 'weekday'
), retained AS (
    SELECT c.mode, c.feed, c.stop_id,
           bool_or(w.trip_id IS NULL AND c.weekday_covered) AS weekday_covered,
           sum(CASE WHEN w.trip_id IS NULL THEN c.weekday ELSE 0 END) AS weekday,
           sum(CASE WHEN w.trip_id IS NULL THEN c.evening ELSE 0 END) AS evening,
           sum(CASE WHEN s.trip_id IS NULL THEN c.sunday ELSE 0 END) AS sunday,
           sum(CASE WHEN a.trip_id IS NULL THEN c.saturday ELSE 0 END) AS saturday
    FROM area_calls c
    LEFT JOIN duplicates w ON w.mode = c.mode AND w.feed = c.feed AND w.trip_id = c.trip_id
                         AND w.kind = 'weekday'
    LEFT JOIN duplicates s ON s.mode = c.mode AND s.feed = c.feed AND s.trip_id = c.trip_id
                         AND s.kind = 'sunday'
    LEFT JOIN duplicates a ON a.mode = c.mode AND a.feed = c.feed AND a.trip_id = c.trip_id
                         AND a.kind = 'saturday'
    GROUP BY c.mode, c.feed, c.stop_id
), served AS (
    -- Choose the physical stop from observations with retained service.
    SELECT r.*, s.* EXCLUDE (feed, stop_id)
    FROM retained r JOIN area_feed_stops s USING (feed, stop_id)
    WHERE r.weekday_covered OR r.sunday > 0 OR r.saturday > 0
), observed AS (
    -- Stops served in the reference week, before trip de-duplication.
    SELECT c.mode, c.feed, c.stop_id
    FROM area_calls c SEMI JOIN area_feed_stops s USING (feed, stop_id)
    WHERE c.weekday_covered OR c.sunday > 0 OR c.saturday > 0
), feed_ranks AS (
    SELECT mode, feed, count(*) AS feed_size FROM (
        SELECT mode, feed, stop_id FROM observed
        UNION
        SELECT 'all', feed, stop_id FROM observed WHERE mode = 'bus'
    ) GROUP BY mode, feed
), owner_candidates AS (
    -- All-mode retains bus stop locations even when the modes use different
    -- Sunday dates. Only service from the all-mode reference days counts there.
    SELECT * FROM served
    UNION ALL
    SELECT b.* REPLACE ('all' AS mode, false AS weekday_covered, 0 AS weekday, 0 AS evening, 0 AS sunday)
    FROM served b ANTI JOIN served a ON a.mode = 'all' AND a.feed = b.feed AND a.stop_id = b.stop_id
    WHERE b.mode = 'bus'
), candidates AS (
    -- Spec: five-decimal cells after six-decimal noise rounding. Each step
    -- scales the float and rounds half to even.
    SELECT o.*, r.feed_size,
           round_even(round_even(o.lat * 1000000, 0) / 1000000 * 100000, 0) AS cell_lat,
           round_even(round_even(o.lon * 1000000, 0) / 1000000 * 100000, 0) AS cell_lon
    FROM owner_candidates o JOIN feed_ranks r USING (mode, feed)
), bus_owners AS (
    SELECT feed, stop_id FROM candidates WHERE mode = 'bus'
    QUALIFY row_number() OVER (
        PARTITION BY cell_lat, cell_lon, name
        ORDER BY feed_size, regexp_replace(feed, '\.zip$', ''), stop_id
    ) = 1
), owners AS (
    SELECT s.*,
        first_value(s.feed) OVER copies AS owner_feed,
        first_value(s.stop_id) OVER copies AS owner_stop,
        first_value(s.x) OVER copies AS owner_x, first_value(s.y) OVER copies AS owner_y,
        first_value(s.lat) OVER copies AS owner_lat, first_value(s.lon) OVER copies AS owner_lon
    -- Spec: the narrower feed (fewest stops in this mode) owns a shared point,
    -- except that all mode keeps the bus-mode owner and its coordinates.
    FROM candidates s
    LEFT JOIN bus_owners b ON s.mode = 'all' AND b.feed = s.feed AND b.stop_id = s.stop_id
    WINDOW copies AS (
        PARTITION BY s.mode, s.cell_lat, s.cell_lon, s.name
        ORDER BY b.stop_id IS NOT NULL DESC, s.feed_size,
            regexp_replace(s.feed, '\.zip$', ''), s.stop_id
    )
), canonical AS (
    SELECT o.mode, o.weekday_covered, o.weekday, o.evening, o.sunday,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_feed ELSE o.feed END AS feed,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_stop ELSE o.stop_id END AS id,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_x ELSE o.x END AS x,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_y ELSE o.y END AS y,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_lat ELSE o.lat END AS lat,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_lon ELSE o.lon END AS lon
    FROM owners o
)
SELECT mode, feed, id, x, y, lat, lon,
       bool_or(weekday_covered) AS weekday_covered,
       sum(weekday) AS weekday, sum(evening) AS evening, sum(sunday) AS sunday
FROM canonical GROUP BY mode, feed, id, x, y, lat, lon;

-- The stop totals replace these feed-level tables. Release their spill blocks
-- before the downstream area and route calculations use the same connection.
DROP TABLE area_calls;
DROP TABLE area_feed_stops;
DROP TABLE area_active_trips;
