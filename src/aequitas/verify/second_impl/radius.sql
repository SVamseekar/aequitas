-- France uses Lambert-93 (EPSG:2154). Adjacent cells bound the candidate
-- search, then a projected Euclidean test applies the inclusive 400 m rule.
CREATE OR REPLACE TEMP TABLE radius_counts AS
WITH stops AS (
    SELECT *, floor(x / 400)::INTEGER AS col, floor(y / 400)::INTEGER AS row
    FROM radius_stops WHERE isfinite(x) AND isfinite(y)
), origins AS (
    SELECT a.*, floor(x / 400)::INTEGER + dx AS col, floor(y / 400)::INTEGER + dy AS row
    FROM radius_origins a, range(-1, 2) i(dx), range(-1, 2) j(dy)
    WHERE isfinite(x) AND isfinite(y)
)
SELECT area_id, count(*) AS nearby_stops, sum(s.weekday) AS weekday, sum(s.evening) AS evening
FROM origins a JOIN stops s USING (col, row)
WHERE (s.x - a.x)^2 + (s.y - a.y)^2 <= 160000
GROUP BY area_id;
