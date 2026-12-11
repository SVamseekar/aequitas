-- Independent date expansion over regular service and dated exceptions.
CREATE OR REPLACE TEMP VIEW regular_service AS
SELECT service_id, try_strptime(start_date, '%Y%m%d')::DATE AS starts,
       try_strptime(end_date, '%Y%m%d')::DATE AS ends,
       [sunday, monday, tuesday, wednesday, thursday, friday, saturday] AS flags
FROM feed_calendar;

CREATE OR REPLACE TEMP VIEW exceptions AS
SELECT service_id, try_strptime("date", '%Y%m%d')::DATE AS service_date,
       min(exception_type)::INTEGER AS kind
FROM feed_exceptions
WHERE exception_type IN ('1', '2')
GROUP BY 1, 2 HAVING service_date IS NOT NULL;

-- Materialised in steps: DuckDB 1.5.0 on 4 threads returned an empty result for the
-- single-view form about 1 run in 15 (France feed 82346), so a feed's bus dates flipped.
CREATE OR REPLACE TEMP TABLE calendar_active AS
WITH days AS (
    SELECT DISTINCT d::DATE AS day
    FROM regular_service, unnest(generate_series(starts, ends, INTERVAL 1 DAY)) dates(d)
    UNION SELECT DISTINCT service_date FROM exceptions
)
SELECT day, service_id FROM days
JOIN regular_service ON day BETWEEN starts AND ends AND flags[dayofweek(day) + 1] = '1'
ANTI JOIN exceptions ON exceptions.service_date = day
                    AND exceptions.service_id = regular_service.service_id
UNION
SELECT day, service_id FROM days
JOIN exceptions ON day = service_date AND exceptions.kind = 1;

CREATE OR REPLACE TEMP TABLE calendar_trip_counts AS
SELECT service_id, sum(coalesce(f.departures, 1)) AS trips
FROM feed_trips t LEFT JOIN frequency_weights f USING (trip_id)
WHERE getvariable('country') <> 'france' OR route_id IN (
    SELECT route_id FROM route_modes
    WHERE mode IN (0, 1, 2, 3, 4, 5, 6, 7, 11, 12)
       OR mode BETWEEN 100 AND 299 OR mode BETWEEN 400 AND 499
       OR mode BETWEEN 700 AND 799 OR mode BETWEEN 900 AND 999
)
GROUP BY service_id;

CREATE OR REPLACE TEMP TABLE days_with_service AS
SELECT day, CASE WHEN dayofweek(day) IN (2, 3, 4) THEN 'weekday'
                 WHEN dayofweek(day) = 6 THEN 'saturday'
                 WHEN dayofweek(day) = 0 THEN 'sunday' END AS kind,
       sum(t.trips)::BIGINT AS trips
FROM calendar_active a JOIN calendar_trip_counts t USING (service_id)
GROUP BY a.day HAVING sum(t.trips) > 0;

CREATE OR REPLACE TEMP TABLE eligible_days AS
SELECT * FROM days_with_service WHERE kind IS NOT NULL AND NOT is_public_holiday(day);
