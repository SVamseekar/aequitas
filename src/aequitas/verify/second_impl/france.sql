CREATE TEMP TABLE source_areas AS
SELECT iris_code AS area_id, population::DOUBLE AS population, fedi_score AS deprivation,
       fedi_decile AS decile, NULL::BIGINT AS correlation_stops, lat, lon
FROM read_parquet(getvariable('areas_path'));

-- Metropolitan NAP bus scope. Stop IDs are scoped by feed in the runner.
CREATE TEMP VIEW eligible_stops AS
SELECT * FROM feed_stops
WHERE lat BETWEEN 41.30 AND 51.20 AND lon BETWEEN -5.20 AND 9.70;

SET VARIABLE evening_from = 1140;
