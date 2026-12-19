INSERT INTO a7_stops
SELECT getvariable('area_feed'), stop_id, lat, lon
FROM feed_stops WHERE lat BETWEEN 35 AND 72 AND lon BETWEEN -25 AND 45
QUALIFY row_number() OVER (PARTITION BY stop_id ORDER BY lat, lon) = 1;

INSERT INTO a7_runs
WITH active AS (
    SELECT t.mode, t.trip_id, t.is_bus, t.signature
    FROM area_active_trips t SEMI JOIN a7_trip_geometry g USING (feed, trip_id)
    WHERE t.feed = getvariable('area_feed') AND t.weekday
), bounds AS (
    SELECT r.trip_id, first(departure ORDER BY sequence NULLS LAST, row_id) AS first_seconds,
           last(departure ORDER BY sequence NULLS LAST, row_id) AS last_seconds
    FROM area_stop_rows r SEMI JOIN frequency_windows USING (trip_id)
    GROUP BY r.trip_id
)
SELECT mode, getvariable('area_feed'), trip_id, is_bus, signature, NULL::BIGINT AS start_seconds
FROM active ANTI JOIN frequency_weights USING (trip_id)
UNION ALL
SELECT mode, getvariable('area_feed'), trip_id, is_bus,
       CASE WHEN signature IS NOT NULL AND first_seconds IS NOT NULL THEN
            array_to_string(list_slice(string_split(signature, '|'), 1, 5), '|') || '|'
            || floor(start_seconds / 60)::BIGINT || '|'
            || coalesce(floor((start_seconds + last_seconds - first_seconds) / 60)::BIGINT, -1)
            || '|' || split_part(signature, '|', 8) END,
       start_seconds
FROM active JOIN frequency_windows USING (trip_id) LEFT JOIN bounds USING (trip_id),
     unnest(range(starts, ends, headway)) runs(start_seconds);
