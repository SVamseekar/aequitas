CREATE TEMP TABLE source_areas AS
SELECT sa_code AS area_id, population::DOUBLE AS population, hp_relative AS deprivation,
       hp_decile AS decile, NULL::BIGINT AS correlation_stops, lat, lon
FROM read_parquet(getvariable('areas_path'));

-- TFI's all-mode feed, clipped to the Republic using the published pack scope.
CREATE TEMP VIEW eligible_stops AS
SELECT * FROM feed_stops
WHERE lat BETWEEN 51.25 AND 55.45 AND lon BETWEEN -10.8 AND -5.88
  AND NOT (lat BETWEEN 54.02 AND 55.32 AND lon BETWEEN -8.18 AND -5.40);

SET VARIABLE evening_from = 1140;
