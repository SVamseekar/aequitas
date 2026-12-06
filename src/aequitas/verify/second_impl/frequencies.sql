CREATE OR REPLACE TEMP MACRO gtfs_seconds(t) AS
    CASE WHEN regexp_full_match(t, '\s*[0-9]+:[0-5][0-9]:[0-5][0-9]\s*') THEN
        try_cast(split_part(trim(t), ':', 1) AS BIGINT) * 3600
        + try_cast(split_part(trim(t), ':', 2) AS BIGINT) * 60
        + try_cast(split_part(trim(t), ':', 3) AS BIGINT)
    END;

-- A trip fingerprint uses clock minutes, including times with omitted seconds.
CREATE OR REPLACE TEMP MACRO gtfs_clock_minute(t) AS
    try_cast(regexp_extract(t, '^\s*(\d+):', 1) AS BIGINT) * 60
    + try_cast(regexp_extract(t, '^\s*\d+:(\d+)', 1) AS BIGINT);

-- Pandas scales the binary float before ties-to-even rounding. DuckDB's
-- decimal-place rounding can send 48.6705 to a different cell.
CREATE OR REPLACE TEMP MACRO gtfs_endpoint_cell(coord) AS
    round_even(coord * 1000, 0) / 1000;

CREATE OR REPLACE TEMP TABLE frequency_windows AS
WITH parsed AS (
    SELECT trip_id, gtfs_seconds(start_time) AS starts, gtfs_seconds(end_time) AS ends,
           try_cast(headway_secs AS DOUBLE) AS headway
    FROM feed_frequencies
)
SELECT trip_id, starts, ends, headway::BIGINT AS headway
FROM parsed WHERE ends > starts AND isfinite(headway) AND headway > 0 AND floor(headway) = headway;

CREATE OR REPLACE TEMP VIEW frequency_weights AS
SELECT trip_id, sum((ends - starts + headway - 1) // headway) AS departures
FROM frequency_windows GROUP BY trip_id;
