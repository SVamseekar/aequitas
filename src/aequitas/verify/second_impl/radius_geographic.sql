-- The geographic grid bounds candidates; WGS84 local meridional/prime-vertical radii
-- measure 400 m without a spatial extension or the pipeline's projected tree.
CREATE OR REPLACE TEMP TABLE radius_counts AS
WITH stops AS (
    SELECT *, floor(lat * 100)::INTEGER AS y, floor(lon * 100)::INTEGER AS x
    FROM proximity_stops WHERE isfinite(lat) AND isfinite(lon)
), origins AS (
    SELECT a.*, floor(lat * 100)::INTEGER + dy AS y, floor(lon * 100)::INTEGER + dx AS x,
           1 - 0.00669437999014 * pow(sin(radians(lat)), 2) AS scale
    FROM source_areas a, range(-1, 2) i(dy), range(-1, 2) j(dx)
    WHERE isfinite(lat) AND isfinite(lon)
)
SELECT area_id, count(*) AS nearby_stops, sum(s.weekday) AS weekday, sum(s.evening) AS evening
FROM origins a JOIN stops s USING (x, y)
WHERE pow(radians(s.lat - a.lat) * 6335439.32729282 / pow(a.scale, 1.5), 2)
    + pow(radians(s.lon - a.lon) * 6378137 * cos(radians(a.lat)) / sqrt(a.scale), 2)
    <= 160000
GROUP BY area_id;
