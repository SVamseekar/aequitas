-- Keep inactive stop IDs for the network footprint, even when they have no
-- service on the reference dates. Only expand templates that contribute service.
CREATE OR REPLACE TEMP VIEW stop_time_rows AS
SELECT t.trip_id, s.stop_id, t.weekday, t.sunday, s.departure_time, s.stop_sequence
FROM feed_stop_times s JOIN selected_trips t USING (trip_id)
WHERE s.stop_id IS NOT NULL AND (getvariable('country') <> 'england' OR t.weekday OR t.sunday);

CREATE OR REPLACE TEMP VIEW departures AS
WITH anchors AS (
    SELECT r.trip_id,
           first(gtfs_seconds(departure_time) ORDER BY try_cast(stop_sequence AS DOUBLE) NULLS LAST,
                 row_id) AS origin
    FROM (SELECT *, row_number() OVER () AS row_id FROM feed_stop_times) r
    JOIN frequency_weights f USING (trip_id)
    JOIN selected_trips t USING (trip_id)
    WHERE t.weekday OR t.sunday
    GROUP BY r.trip_id
)
SELECT stop_id, weekday, sunday,
       try_cast(regexp_extract(departure_time, '^\s*(\d+):', 1) AS BIGINT) * 60
       + try_cast(regexp_extract(departure_time, '^\s*\d+:(\d+)', 1) AS BIGINT) AS minute
FROM stop_time_rows ANTI JOIN anchors USING (trip_id)
UNION ALL
SELECT stop_id, weekday, sunday,
       floor((gtfs_seconds(departure_time) - origin + departure) / 60)::BIGINT AS minute
FROM stop_time_rows JOIN anchors USING (trip_id) JOIN frequency_windows USING (trip_id),
     unnest(range(starts, ends, headway)) departures(departure);

CREATE OR REPLACE TEMP TABLE feed_counts AS
SELECT stop_id,
       count(*) FILTER (WHERE weekday) AS weekday,
       count(*) FILTER (WHERE weekday AND minute >= getvariable('evening_from')) AS evening,
       count(*) FILTER (WHERE sunday) AS sunday
FROM departures GROUP BY stop_id;
