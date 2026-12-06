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
      AND ((d.kind = 'weekday' AND t.weekday) OR (d.kind = 'sunday' AND t.sunday))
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
), duplicates AS (
    SELECT t.mode, t.kind, t.feed, t.trip_id
    FROM trip_days t JOIN previous_feeds p USING (mode, kind, signature, feed)
    QUALIFY row_number() OVER (PARTITION BY t.mode, t.kind, t.signature, t.feed
                              ORDER BY t.trip_id) <= p.prior
), departures AS (
    SELECT c.mode, c.feed, c.stop_id,
           sum(CASE WHEN w.trip_id IS NULL THEN c.weekday ELSE 0 END) AS weekday,
           sum(CASE WHEN w.trip_id IS NULL THEN c.evening ELSE 0 END) AS evening,
           sum(CASE WHEN s.trip_id IS NULL THEN c.sunday ELSE 0 END) AS sunday
    FROM area_calls c
    LEFT JOIN duplicates w ON w.mode = c.mode AND w.feed = c.feed AND w.trip_id = c.trip_id
                         AND w.kind = 'weekday'
    LEFT JOIN duplicates s ON s.mode = c.mode AND s.feed = c.feed AND s.trip_id = c.trip_id
                         AND s.kind = 'sunday'
    GROUP BY c.mode, c.feed, c.stop_id
), owners AS (
    SELECT *,
        first_value(feed) OVER copies AS owner_feed,
        first_value(stop_id) OVER copies AS owner_stop,
        first_value(x) OVER copies AS owner_x, first_value(y) OVER copies AS owner_y,
        first_value(lat) OVER copies AS owner_lat, first_value(lon) OVER copies AS owner_lon
    FROM area_feed_stops
    WINDOW copies AS (PARTITION BY mode, round_even(lat, 5), round_even(lon, 5), name
                      ORDER BY regexp_replace(feed, '\.zip$', ''), stop_id)
), canonical AS (
    SELECT o.mode, o.dated, d.weekday, d.evening, d.sunday,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_feed ELSE o.feed END AS feed,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_stop ELSE o.stop_id END AS id,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_x ELSE o.x END AS x,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_y ELSE o.y END AS y,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_lat ELSE o.lat END AS lat,
        CASE WHEN o.name != '' AND o.feed != o.owner_feed THEN o.owner_lon ELSE o.lon END AS lon
    FROM owners o LEFT JOIN departures d USING (mode, feed, stop_id)
)
SELECT mode, feed, id, x, y, lat, lon,
       sum(CASE WHEN dated THEN coalesce(weekday, 0) END) AS weekday,
       sum(CASE WHEN dated THEN coalesce(evening, 0) END) AS evening,
       sum(CASE WHEN dated THEN coalesce(sunday, 0) END) AS sunday
FROM canonical GROUP BY mode, feed, id, x, y, lat, lon;

-- The stop totals replace these feed-level tables. Release their spill blocks
-- before the downstream area and route calculations use the same connection.
DROP TABLE area_calls;
DROP TABLE area_feed_stops;
DROP TABLE area_active_trips;
