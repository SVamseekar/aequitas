-- BODS departures are assigned to the LSOA containing their stop point.
-- The spatial extension must be installed locally before running this query.
CREATE TEMP TABLE england_boundaries AS
SELECT f.properties.LSOA21CD::VARCHAR AS area_id,
       ST_GeomFromGeoJSON(f.geometry::JSON) AS geom
FROM read_json(getvariable('boundaries_path'), maximum_object_size = 536870912),
     unnest(features) t(f);

INSERT INTO england_service
WITH timed AS (
    SELECT stop_id, weekday, sunday, minute,
           minute - lag(minute) OVER (PARTITION BY stop_id, weekday ORDER BY minute) AS gap
    FROM (SELECT DISTINCT stop_id, weekday, false AS sunday, minute FROM departures
          WHERE weekday AND minute IS NOT NULL)
), gaps AS (
    SELECT stop_id, round(avg(gap) FILTER (WHERE gap > 0), 1) AS headway
    FROM timed GROUP BY stop_id
), spans AS (
    SELECT stop_id, min(minute) FILTER (WHERE weekday) AS first_departure,
           max(minute) FILTER (WHERE weekday) AS last_departure
    FROM departures GROUP BY stop_id
), located AS (
    SELECT stop_id, min(area_id) AS area_id FROM feed_stops
    JOIN england_boundaries ON ST_Within(ST_Point(lon, lat), geom)
    GROUP BY stop_id
), by_area AS (
    SELECT area_id, sum(weekday) AS weekday, sum(evening) AS evening,
           coalesce(sum(sunday), 0) AS sunday,
           min(first_departure) AS first_departure, max(last_departure) AS last_departure,
           avg(headway) FILTER (WHERE weekday > 0) AS headway
    FROM located JOIN feed_counts USING (stop_id)
    LEFT JOIN gaps USING (stop_id) LEFT JOIN spans USING (stop_id)
    GROUP BY area_id
)
SELECT area_id, weekday, evening, coalesce(last_departure >= 1140, false),
       CASE WHEN weekday = 0 THEN 0 ELSE round(
            40 * greatest(0, 1 - coalesce(headway, 60) / 60)
          + 20 * least(1, coalesce(last_departure - first_departure, 0) / 1080)
          + 20 * least(1, weekday / 100)
          + 10 * least(1, greatest(0, (coalesce(last_departure, 1080) - 1080) / 240))
          + 10 * least(1, 2 * sunday / weekday), 2) / 100 END AS quality
FROM by_area;
