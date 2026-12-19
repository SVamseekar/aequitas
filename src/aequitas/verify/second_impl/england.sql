-- Area inputs come from the processed census/IMD join and ONS population centres.
CREATE TEMP TABLE source_areas AS
SELECT m.lsoa_cd AS area_id, population::DOUBLE AS population, imd_score AS deprivation,
       imd_decile AS decile, stop_count AS correlation_stops, c.lat, c.lon
FROM read_parquet(getvariable('areas_path')) m
LEFT JOIN read_parquet(getvariable('centroids_path')) c ON m.lsoa_cd = c.lsoa_code;

INSERT INTO proximity_stops
SELECT ATCOCode, Latitude, Longitude, NULL, NULL
FROM read_parquet(getvariable('stops_path'))
WHERE StopType IN ('BCT', 'BCS', 'BCE') AND lower(Status) = 'active';

SET VARIABLE score_population = 56490056.0;
SET VARIABLE evening_from = 1110;
