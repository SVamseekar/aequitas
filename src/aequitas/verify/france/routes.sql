CREATE TEMP MACRO route_haversine(a, b, c, d) AS
    CASE WHEN a IS NOT NULL AND b IS NOT NULL AND c IS NOT NULL AND d IS NOT NULL THEN
        12742 * asin(sqrt(least(1, sin(radians(c - a) / 2)^2
            + cos(radians(a)) * cos(radians(c)) * sin(radians(d - b) / 2)^2)))
    END;

CREATE TEMP MACRO route_published_distance(s) AS
    CASE WHEN nullif(trim(s), '') IS NULL THEN NULL
         WHEN isfinite(try_cast(s AS DOUBLE)) THEN try_cast(s AS DOUBLE)
         ELSE 'Infinity'::DOUBLE END;

CREATE TEMP TABLE route_trips (
    feed VARCHAR, mode VARCHAR, route_id VARCHAR, trip_id VARCHAR,
    route_label VARCHAR, operator VARCHAR, weight BIGINT, undated BOOLEAN,
    weekday DATE, saturday DATE, sunday DATE, signature VARCHAR,
    shape_km DOUBLE, stop_km DOUBLE, is_bus BOOLEAN
);
-- Routes whose every reference weekday trip is on demand (on_demand.py).
CREATE TEMP TABLE route_on_demand (feed VARCHAR, mode VARCHAR, route_id VARCHAR);
CREATE TEMP TABLE route_stops (
    feed VARCHAR, mode VARCHAR, route_id VARCHAR, stop_id VARCHAR, lat DOUBLE, lon DOUBLE
);

-- next phase
CREATE OR REPLACE TEMP TABLE route_feed_trips AS
WITH routes AS (
    SELECT route_id, try_cast(route_type AS DOUBLE) AS route_type,
           coalesce(route_short_name, route_long_name, '') AS route_label, agency_id
    FROM route_raw_routes WHERE route_id IS NOT NULL
    QUALIFY row_number() OVER (PARTITION BY route_id ORDER BY row_id) = 1
), operators AS (
    SELECT agency_id,
           nullif(trim(regexp_replace(agency_name, '[\s\p{Z}\v\x{85}\x{1C}-\x{1F}]+', ' ', 'g')),
                  '') AS agency_name,
           count(*) OVER () AS agency_count
    FROM route_raw_agency WHERE agency_name IS NOT NULL
    QUALIFY row_number() OVER (PARTITION BY agency_id ORDER BY row_id) = 1
), modes AS (
    SELECT 'bus' AS mode, * FROM routes WHERE route_type = trunc(route_type) AND (/*BUS_TYPES*/)
    UNION ALL
    SELECT 'all', * FROM routes WHERE route_type = trunc(route_type) AND (/*ALL_TYPES*/)
), dates AS (
    SELECT * FROM route_feed_dates WHERE feed = getvariable('route_feed')
), active AS (
    SELECT d.mode, d.kind, d.day, c.service_id
    FROM dates d JOIN regular_service c
        ON d.day BETWEEN c.starts AND c.ends AND c.flags[dayofweek(d.day) + 1] = '1'
    ANTI JOIN exceptions e ON e.service_date = d.day AND e.service_id = c.service_id
    UNION
    SELECT d.mode, d.kind, d.day, e.service_id
    FROM dates d JOIN exceptions e ON e.service_date = d.day AND e.kind = 1
), flags AS (
    SELECT mode, service_id, max(day) FILTER (WHERE kind = 'weekday') AS weekday,
           max(day) FILTER (WHERE kind = 'saturday') AS saturday,
           max(day) FILTER (WHERE kind = 'sunday') AS sunday
    FROM active GROUP BY mode, service_id
), trips AS (
    SELECT t.* FROM route_raw_trips t SEMI JOIN area_clean_trips c
        ON t.trip_id = c.trip_id AND t.route_id = c.route_id
        AND t.service_id IS NOT DISTINCT FROM c.service_id
    QUALIFY row_number() OVER (PARTITION BY t.trip_id ORDER BY row_id) = 1
)
SELECT m.*, t.trip_id, t.shape_id, f.weekday, f.saturday, f.sunday,
       coalesce(fw.departures, 1)::BIGINT AS weight,
       NOT getvariable('route_has_calendar') AS undated,
       coalesce(a.agency_name, single.agency_name, m.agency_id,
                'unknown (' || regexp_replace(getvariable('route_feed'), '\.zip$', '') || ')')
           AS operator
FROM trips t JOIN modes m USING (route_id)
LEFT JOIN flags f ON f.mode = m.mode AND f.service_id = t.service_id
LEFT JOIN frequency_weights fw USING (trip_id)
LEFT JOIN operators a USING (agency_id)
LEFT JOIN operators single ON single.agency_count = 1 AND m.agency_id IS NULL
WHERE f.service_id IS NOT NULL OR NOT getvariable('route_has_calendar');

CREATE OR REPLACE TEMP TABLE route_feed_all_calls AS
WITH stops AS (
    SELECT stop_id, try_cast(stop_lat AS DOUBLE) AS lat, try_cast(stop_lon AS DOUBLE) AS lon
    FROM route_raw_stops WHERE stop_id IS NOT NULL
    QUALIFY row_number() OVER (PARTITION BY stop_id ORDER BY row_id) = 1
), checked_stops AS (
    -- Same coordinate bounds as the production France network (including cross-border routes).
    SELECT stop_id, CASE WHEN lat BETWEEN 35 AND 72 AND lon BETWEEN -25 AND 45 THEN lat END AS lat,
           CASE WHEN lat BETWEEN 35 AND 72 AND lon BETWEEN -25 AND 45 THEN lon END AS lon
    FROM stops
)
SELECT t.trip_id, t.stop_id, try_cast(t.stop_sequence AS DOUBLE) AS seq, t.row_id,
       gtfs_clock_minute(coalesce(t.departure_time, t.arrival_time)) AS minute,
       gtfs_seconds(coalesce(t.arrival_time, t.departure_time)) AS arrival,
       gtfs_seconds(coalesce(t.departure_time, t.arrival_time)) AS departure,
       route_published_distance(t.shape_dist_traveled) AS distance, s.lat, s.lon
FROM route_raw_stop_times t LEFT JOIN checked_stops s USING (stop_id)
SEMI JOIN route_feed_trips USING (trip_id);

CREATE OR REPLACE TEMP VIEW route_feed_calls AS
SELECT * FROM route_feed_all_calls WHERE isfinite(seq) AND stop_id IS NOT NULL;

CREATE OR REPLACE TEMP TABLE route_feed_shape_points AS
SELECT shape_id, try_cast(shape_pt_lat AS DOUBLE) AS lat,
       try_cast(shape_pt_lon AS DOUBLE) AS lon,
       try_cast(shape_pt_sequence AS DOUBLE) AS seq, row_id,
       route_published_distance(shape_dist_traveled) AS distance
FROM route_raw_shapes SEMI JOIN route_feed_trips USING (shape_id)
WHERE shape_id <> '';

CREATE OR REPLACE TEMP MACRO route_in_shape_batch(shape) AS
    hash(shape) % getvariable('route_shape_batches') = getvariable('route_shape_batch');

CREATE OR REPLACE TEMP VIEW route_feed_shapes AS
SELECT shape_id, list(lat ORDER BY seq, row_id) AS latitudes,
       list(lon ORDER BY seq, row_id) AS longitudes,
       list(seq ORDER BY seq, row_id) AS sequences,
       list(distance ORDER BY seq, row_id) AS distances
FROM route_feed_shape_points WHERE route_in_shape_batch(shape_id) GROUP BY shape_id;

CREATE OR REPLACE TEMP VIEW route_feed_shape_patterns AS
WITH shaped AS (
    SELECT DISTINCT trip_id, shape_id, route_type FROM route_feed_trips
    WHERE shape_id <> '' AND route_in_shape_batch(shape_id)
), legs AS (
    SELECT c.*, shape_id, route_type,
           seq > lag(seq, 1, -1) OVER w AS increasing
    FROM route_feed_all_calls c JOIN shaped USING (trip_id)
    WINDOW w AS (PARTITION BY trip_id ORDER BY seq, row_id)
), trips AS (
    SELECT trip_id, shape_id, route_type, list(lat ORDER BY seq, row_id) AS latitudes,
           list(lon ORDER BY seq, row_id) AS longitudes,
           list(distance ORDER BY seq, row_id) AS distances,
           list(arrival ORDER BY seq, row_id) AS arrivals,
           list(departure ORDER BY seq, row_id) AS departures
    FROM legs GROUP BY trip_id, shape_id, route_type
    HAVING count(*) >= 2 AND bool_and(lat IS NOT NULL AND lon IS NOT NULL
        AND coalesce(isfinite(seq) AND seq = trunc(seq) AND increasing, false))
)
SELECT shape_id, route_type, latitudes, longitudes, distances, arrivals, departures,
       list(trip_id) AS trip_ids
FROM trips GROUP BY ALL;

CREATE OR REPLACE TEMP TABLE route_feed_shape_lengths (trip_id VARCHAR, km DOUBLE);

-- measure shapes

INSERT INTO route_on_demand
SELECT getvariable('route_feed'), t.mode, t.route_id
FROM route_feed_trips t JOIN route_feed_on_demand d USING (trip_id)
WHERE t.weekday IS NOT NULL GROUP BY t.mode, t.route_id HAVING bool_and(d.on_demand);

INSERT INTO route_stops
SELECT DISTINCT getvariable('route_feed'), t.mode, t.route_id, c.stop_id, c.lat, c.lon
FROM route_feed_calls c JOIN route_feed_trips t USING (trip_id);

INSERT INTO route_trips
WITH trip_geometry AS (
    SELECT trip_id, nullif(sum(leg), 0) AS stop_km, count(*) AS n,
           gtfs_endpoint_cell(first(lat ORDER BY seq, row_id)) AS a,
           gtfs_endpoint_cell(first(lon ORDER BY seq, row_id)) AS b,
           gtfs_endpoint_cell(last(lat ORDER BY seq, row_id)) AS c,
           gtfs_endpoint_cell(last(lon ORDER BY seq, row_id)) AS d,
           first(minute ORDER BY seq, row_id) AS start_minute,
           last(minute ORDER BY seq, row_id) AS end_minute
    FROM (
        SELECT *, route_haversine(
            lag(lat IGNORE NULLS) OVER w, lag(lon IGNORE NULLS) OVER w, lat, lon
        ) AS leg
        FROM route_feed_calls WINDOW w AS (PARTITION BY trip_id ORDER BY seq, row_id)
    ) GROUP BY trip_id
)
SELECT getvariable('route_feed'), mode, route_id, trip_id, route_label, operator,
       weight, undated, weekday, saturday, sunday,
       CASE WHEN start_minute IS NOT NULL AND a IS NOT NULL AND b IS NOT NULL
                 AND c IS NOT NULL AND d IS NOT NULL AND (a != c OR b != d)
            THEN concat_ws('|', route_type, a, b, c, d, start_minute, coalesce(end_minute, -1), n)
       END,
       km,
       stop_km, (/*BUS_TYPES*/)
FROM route_feed_trips JOIN trip_geometry USING (trip_id)
LEFT JOIN route_feed_shape_lengths USING (trip_id);

DROP TABLE route_feed_all_calls;
DROP TABLE route_feed_shape_points;
DROP TABLE route_feed_shape_lengths;

-- next phase
-- Resolve mirror feeds by schedule fingerprint and date. Keep same-feed
-- multiplicity and prioritize the narrower feed on the shared reference day.
CREATE TEMP TABLE route_kept_days AS
WITH trip_days AS (
    SELECT t.*, d.kind, d.day, f.national_day
    FROM route_trips t
    CROSS JOIN LATERAL (VALUES ('weekday', weekday),
        ('saturday', saturday), ('sunday', sunday)) d(kind, day)
    JOIN route_feed_dates f ON f.feed = t.feed AND f.mode = t.mode AND f.kind = d.kind
    WHERE d.day IS NOT NULL AND t.weight > 0 AND NOT t.undated
), sizes AS (
    SELECT mode, feed, count(*) AS feed_size FROM route_trips GROUP BY mode, feed
), candidates AS (
    SELECT t.mode, t.feed, t.trip_id, t.kind, t.signature,
           row_number() OVER (PARTITION BY t.mode, t.kind, t.signature, t.feed
                              ORDER BY t.trip_id) AS occurrence,
           feed_size
    FROM trip_days t JOIN sizes USING (mode, feed)
    WHERE signature IS NOT NULL AND day IS NOT DISTINCT FROM national_day
      AND NOT (t.mode = 'all' AND t.kind = 'weekday' AND t.is_bus)
), mode_duplicates AS (
    SELECT mode, feed, trip_id, kind FROM candidates
    QUALIFY row_number() OVER (PARTITION BY mode, kind, signature, occurrence
                               ORDER BY feed_size, regexp_replace(feed, '\.zip$', '')) > 1
), duplicates AS (
    SELECT mode, feed, trip_id, kind FROM mode_duplicates
    UNION ALL
    -- Both modes use the same weekday. Adding rail must not change bus ownership.
    SELECT 'all', feed, trip_id, kind FROM mode_duplicates
    WHERE mode = 'bus' AND kind = 'weekday'
)
SELECT mode, feed, trip_id, kind, weight FROM trip_days
ANTI JOIN duplicates USING (mode, feed, trip_id, kind);

CREATE TEMP TABLE route_lines AS
WITH alive AS (
    SELECT mode, feed, trip_id, coalesce(sum(weight) FILTER (WHERE kind = 'weekday'), 0) AS weekday_trips
    FROM route_kept_days GROUP BY mode, feed, trip_id
), lines AS (
    SELECT t.mode, t.feed, t.route_id, first(t.route_label ORDER BY t.trip_id) AS route_label,
           first(t.operator ORDER BY t.trip_id) AS operator,
           sum(weekday_trips)::BIGINT AS weekday_trips,
           coalesce(max(shape_km), max(stop_km)) AS length_km
    FROM route_trips t LEFT JOIN alive a USING (mode, feed, trip_id)
    WHERE t.undated OR a.trip_id IS NOT NULL GROUP BY t.mode, t.feed, t.route_id
), placed AS (
    SELECT s.mode, s.feed, s.route_id, s.stop_id, p.region, p.label, p.density,
           p.commune
    FROM route_stops s SEMI JOIN lines USING (mode, feed, route_id)
    LEFT JOIN route_stop_places p USING (lat, lon)
), primary_regions AS (
    SELECT mode, feed, route_id, region, label
    FROM placed JOIN route_regions USING (region, label)
    GROUP BY mode, feed, route_id, region, label, region_code
    QUALIFY row_number() OVER (PARTITION BY mode, feed, route_id
                               ORDER BY count(DISTINCT stop_id) DESC, region_code) = 1
), catchments AS (
    SELECT mode, feed, route_id, count(DISTINCT stop_id) AS stop_count,
           CASE WHEN count(DISTINCT stop_id) FILTER (WHERE density BETWEEN 1 AND 7) > 0 THEN
               CASE WHEN count(DISTINCT stop_id) FILTER (WHERE density BETWEEN 1 AND 4)
                             > 0.8 * count(DISTINCT stop_id) FILTER (WHERE density BETWEEN 1 AND 7)
                        THEN 'urban'
                    WHEN count(DISTINCT stop_id) FILTER (WHERE density BETWEEN 5 AND 7)
                             > 0.8 * count(DISTINCT stop_id) FILTER (WHERE density BETWEEN 1 AND 7)
                        THEN 'rural'
                    ELSE 'mixed' END
           END AS classification
    FROM placed GROUP BY mode, feed, route_id
), aom_stops AS (
    SELECT mode, feed, route_id, stop_id, aom FROM placed JOIN route_aom USING (commune)
), aom_counts AS (
    SELECT mode, feed, route_id, aom, count(DISTINCT stop_id) AS n
    FROM aom_stops GROUP BY mode, feed, route_id, aom
), known_stops AS (
    SELECT mode, feed, route_id, count(DISTINCT stop_id) AS n
    FROM aom_stops GROUP BY mode, feed, route_id
), crossing AS (
    -- Crossing requires known stops that cannot all be served by one authority.
    SELECT s.mode, s.feed, s.route_id, max(a.n) < s.n AS cross_aom
    FROM known_stops s JOIN aom_counts a USING (mode, feed, route_id)
    GROUP BY s.mode, s.feed, s.route_id, s.n
)
SELECT l.*, c.stop_count, c.classification, a.cross_aom, p.region, p.label
FROM lines l JOIN primary_regions p USING (mode, feed, route_id)
JOIN catchments c USING (mode, feed, route_id) LEFT JOIN crossing a USING (mode, feed, route_id);

CREATE TEMP TABLE route_scoped AS
SELECT s.mode, s.region, s.urban_rural, r.* EXCLUDE (mode, region)
FROM route_scopes s JOIN route_lines r ON s.mode = r.mode
    AND (s.region = 'all' OR s.region = r.region)
    AND (s.urban_rural = 'all' OR s.urban_rural = r.classification);

-- Values are unrounded. SECTION_METRICS compares them with half a unit of the
-- published decimal place, so a value at a rounding boundary cannot flip.
CREATE TEMP TABLE route_computed AS
WITH land AS (
    SELECT region, label, types.urban_rural, sum(area_km2) AS area_km2
    FROM route_land, (VALUES ('all'), ('urban'), ('rural')) types(urban_rural)
    WHERE types.urban_rural = 'all' OR (types.urban_rural = 'urban' AND density BETWEEN 1 AND 4)
                                  OR (types.urban_rural = 'rural' AND density BETWEEN 5 AND 7)
    GROUP BY region, label, types.urban_rural HAVING sum(area_km2) > 0
), densities AS (
    SELECT s.mode, s.urban_rural, s.region, a.label, a.area_km2,
           count(r.route_id) AS n_routes, count(r.route_id) / a.area_km2 AS value
    FROM route_scopes s JOIN land a USING (region, urban_rural)
    LEFT JOIN route_scoped r USING (mode, region, urban_rural)
    GROUP BY s.mode, s.urban_rural, s.region, a.label, a.area_km2
), density_summary AS (
    SELECT mode, urban_rural,
           to_json(list(json_object('code', region, 'label', label, 'value', value,
               'n_routes', n_routes, 'area_km2', area_km2) ORDER BY value DESC, region)) AS regions,
           sum(n_routes) / sum(area_km2) AS national_routes_per_km2
    FROM densities GROUP BY mode, urban_rural
), frequency_routes AS (
    SELECT r.mode, r.region, r.urban_rural, r.weekday_trips, r.route_label, r.operator, r.label,
           regexp_replace(r.feed, '\.zip$', '') || ':' || r.route_id AS route_key,
           d.route_id IS NOT NULL AS on_demand
    FROM route_scoped r LEFT JOIN route_on_demand d USING (mode, feed, route_id)
    WHERE r.weekday_trips > 0
), frequency_ranks AS (
    SELECT mode, region, urban_rural, weekday_trips, route_key,
           -- Match the explicit France network ranking on the full route key.
           row_number() OVER (PARTITION BY mode, region, urban_rural
                              ORDER BY weekday_trips DESC, route_key ASC) AS highest,
           count(*) OVER (PARTITION BY mode, region, urban_rural) AS cohort_size,
           json_object('route_short_name', route_label, 'agency_name', operator,
                'n_trips_per_day', weekday_trips, 'primary_region', label) AS record
    FROM frequency_routes WHERE NOT on_demand
), ranked AS (
    SELECT mode, region, urban_rural, count(*) AS n_routes,
           to_json(list(record ORDER BY highest) FILTER (WHERE highest <= 5)) AS top_routes,
           -- Take the tail after excluding the top five, then display low frequency first.
           coalesce(to_json(list(record ORDER BY weekday_trips ASC, route_key ASC)
                   FILTER (WHERE highest > greatest(5, cohort_size - 5))), '[]'::JSON)
               AS bottom_routes
    FROM frequency_ranks GROUP BY mode, region, urban_rural
), listed AS (
    SELECT mode, region, urban_rural,
           coalesce(to_json(list(json_object('route_id', route_key,
               'route_short_name', route_label,
               'reason', getvariable('route_on_demand_reason')) ORDER BY route_key)
               FILTER (WHERE on_demand)), '[]'::JSON) AS on_demand_routes
    FROM frequency_routes GROUP BY mode, region, urban_rural
), frequency AS (
    SELECT * FROM listed LEFT JOIN ranked USING (mode, region, urban_rural)
), route_values AS (
    SELECT mode, region, urban_rural, label, feed, route_id, section_id, value
    FROM route_scoped, LATERAL (VALUES ('c1_route_length', length_km),
        ('c2_stops_per_route', stop_count::DOUBLE)) fields(section_id, value)
    WHERE value IS NOT NULL
), distribution AS (
    SELECT mode, region, urban_rural, section_id, count(*) AS n_observed, avg(value) AS mean,
           median(value) AS median, stddev_samp(value) AS std,
           quantile_cont(value, 0.10) AS p10, quantile_cont(value, 0.90) AS p90,
           quantile_cont(value, 0.25) AS q1, quantile_cont(value, 0.75) AS q3
    FROM route_values GROUP BY mode, region, urban_rural, section_id
), extremes AS (
    SELECT d.mode, d.region, d.urban_rural, d.section_id,
           count(*) FILTER (WHERE value < q1 - 3 * (q3 - q1) OR value > q3 + 3 * (q3 - q1))
               AS n_outliers
    FROM distribution d JOIN route_values
      USING (mode, region, urban_rural, section_id)
    GROUP BY d.mode, d.region, d.urban_rural, d.section_id
), boxes AS (
    SELECT mode, region, urban_rural, section_id, label, min(value) AS low, max(value) AS high,
           quantile_cont(value, 0.25) AS q1, median(value) AS median,
           quantile_cont(value, 0.75) AS q3
    FROM route_values GROUP BY mode, region, urban_rural, section_id, label
), box_rows AS (
    SELECT b.mode, b.region, b.urban_rural, b.section_id, b.label,
           json_object('label', b.label, 'min', low, 'max', high,
               'q1', q1, 'median', median, 'q3', q3,
               'outliers', coalesce(to_json(list(value ORDER BY feed, route_id)
                   FILTER (WHERE value < q1 - 1.5 * (q3 - q1) OR value > q3 + 1.5 * (q3 - q1))[:50]),
                   '[]'::JSON)) AS record
    FROM boxes b JOIN route_values USING (mode, region, urban_rural, section_id, label)
    GROUP BY b.mode, b.region, b.urban_rural, b.section_id, b.label, low, high, q1, median, q3
), box_charts AS (
    SELECT mode, region, urban_rural, section_id, to_json(list(record ORDER BY label)) AS groups
    FROM box_rows GROUP BY mode, region, urban_rural, section_id
), bin_counts AS (
    SELECT mode, region, urban_rural, section_id, count(*) AS n,
           CASE WHEN value < 5 THEN 1 WHEN value < 10 THEN 2 WHEN value < 20 THEN 3
                WHEN value < 40 THEN 4 WHEN value < 80 THEN 5 ELSE 6 END AS bin
    FROM route_values GROUP BY mode, region, urban_rural, section_id, bin
), histogram AS (
    SELECT mode, region, urban_rural, section_id,
           to_json(list(json_object('label', CASE WHEN section_id = 'c1_route_length'
               THEN ['0–5 km', '5–10 km', '10–20 km', '20–40 km', '40–80 km', '80+ km'][bin]
               ELSE ['1–4', '5–9', '10–19', '20–39', '40–79', '80+'][bin] END,
               'value', n) ORDER BY bin)) AS bins
    FROM bin_counts GROUP BY mode, region, urban_rural, section_id
), operator_counts AS (
    SELECT mode, region, urban_rural, operator, count(*) AS n FROM route_scoped GROUP BY ALL
), hhi AS (
    SELECT mode, region, urban_rural,
           10000 * sum(n::DOUBLE ^ 2) / sum(n)::DOUBLE ^ 2 AS hhi,
           first(operator ORDER BY n DESC, operator ASC) AS top_operator,
           100 * max(n) / sum(n) AS top_operator_share
    FROM operator_counts GROUP BY mode, region, urban_rural
), hhi_regions AS (
    SELECT mode, urban_rural,
           to_json(list(json_object('name', label, 'region_name', label, 'hhi', hhi,
               'top_operator', top_operator, 'top_operator_share', top_operator_share)
               ORDER BY label)) AS by_region
    FROM hhi JOIN route_regions USING (region) GROUP BY mode, urban_rural
), mix AS (
    SELECT mode, region, count(*) FILTER (WHERE classification = 'urban') AS n_urban,
           count(*) FILTER (WHERE classification = 'rural') AS n_rural,
           count(*) FILTER (WHERE classification = 'mixed') AS n_mixed
    FROM route_scoped WHERE urban_rural = 'all' AND classification IS NOT NULL
    GROUP BY mode, region
), topology AS (
    SELECT mode, region, urban_rural, count(*) FILTER (WHERE cross_aom) AS n_cross_aom,
           100.0 * count(*) FILTER (WHERE cross_aom) / count(*) AS pct_cross_aom,
           avg(length_km) AS mean_length
    FROM route_scoped WHERE cross_aom IS NOT NULL GROUP BY mode, region, urban_rural
), corridors AS (
    SELECT mode, urban_rural, json_group_object(label, n) AS by_region
    FROM (
        SELECT mode, urban_rural, label, count(*) AS n FROM route_scoped
        WHERE region = 'all' AND cross_aom GROUP BY mode, urban_rural, label
    ) GROUP BY mode, urban_rural
), correlation AS (
    SELECT mode, region, urban_rural, regr_count(length_km, stop_count) AS n,
           corr(length_km, stop_count) AS r
    FROM route_scoped GROUP BY mode, region, urban_rural
)
SELECT s.*, 'a1_route_density' AS section_id, json_object(
    'regions', coalesce(d.regions, '[]'::JSON),
    'national_routes_per_km2', d.national_routes_per_km2
) AS payload FROM route_scopes s LEFT JOIN density_summary d USING (mode, urban_rural)
WHERE d.regions IS NOT NULL OR s.mode IN (SELECT mode FROM route_lines)
UNION ALL
SELECT mode, region, urban_rural, 'b4_route_frequency',
    json_object('n_routes', n_routes, 'top_routes', top_routes,
                'bottom_routes', bottom_routes, 'on_demand_routes', on_demand_routes)
FROM frequency
UNION ALL
SELECT mode, region, urban_rural, section_id,
    json_object('mean', mean, 'median', median, 'std', std,
        'cv', std / nullif(mean, 0), 'iqr', q3 - q1,
        'p10', p10, 'p90', p90, 'n_outliers', n_outliers,
        'n_observed', n_observed, 'groups', groups, 'bins', bins)
FROM distribution
JOIN extremes USING (mode, region, urban_rural, section_id)
JOIN box_charts USING (mode, region, urban_rural, section_id)
JOIN histogram USING (mode, region, urban_rural, section_id)
UNION ALL
SELECT DISTINCT s.mode, s.region, s.urban_rural, section_id, json_object('n_observed', 0)
FROM route_scoped s
CROSS JOIN (VALUES ('c1_route_length'), ('c2_stops_per_route')) sections(section_id)
ANTI JOIN distribution USING (mode, region, urban_rural, section_id)
UNION ALL
SELECT h.mode, h.region, h.urban_rural, sid, json_object('hhi', h.hhi, 'by_region', r.by_region)
FROM hhi h JOIN hhi_regions r USING (mode, urban_rural),
     (VALUES ('c3_operator_hhi'), ('bsa2_operator_concentration')) sections(sid)
UNION ALL
SELECT s.*, 'c4_urban_rural_routes',
    json_object('n_urban', n_urban, 'n_rural', n_rural, 'n_mixed', n_mixed,
                'n_cross_la', n_cross_aom, 'pct_cross_la', pct_cross_aom)
FROM route_scopes s LEFT JOIN mix m USING (mode, region)
LEFT JOIN topology t USING (mode, region, urban_rural)
UNION ALL
SELECT mode, region, urban_rural, 'c5_length_vs_frequency',
    json_object('r', CASE WHEN n >= 3 AND isfinite(r) THEN r END, 'n', n)
FROM correlation
UNION ALL
SELECT t.mode, t.region, t.urban_rural, 'c7_network_topology',
    json_object('n_cross_la', n_cross_aom, 'pct_cross_la', pct_cross_aom,
                'mean_length', mean_length,
                -- Nationally, no crossing route is an observed empty map, not unknown.
                'cross_aom_by_region', CASE WHEN t.region = 'all'
                                            THEN coalesce(c.by_region, '{}'::JSON) END)
FROM topology t LEFT JOIN corridors c ON t.mode = c.mode AND t.urban_rural = c.urban_rural
    AND t.region = 'all';

-- One row per scope and route section. A field that is null, or holds a null
-- entry, carries unavailable[field]; a scope with no computed row is emitted
-- with every field null and its reason, instead of being absent.
CREATE TEMP TABLE route_section_stats AS
WITH fields(section_id, field, reason) AS (VALUES
    ('a1_route_density', 'regions', 'No région with land area for this filter'),
    ('a1_route_density', 'national_routes_per_km2', 'No région with land area for this filter'),
    ('b4_route_frequency', 'n_routes', 'No route with weekday departures in this scope'),
    ('b4_route_frequency', 'top_routes', 'No route with weekday departures in this scope'),
    ('b4_route_frequency', 'bottom_routes', 'No route with weekday departures in this scope'),
    ('b4_route_frequency', 'on_demand_routes', 'No route with weekday departures in this scope'),
    ('c1_route_length', 'mean', 'No route with an observed length in this scope'),
    ('c1_route_length', 'median', 'No route with an observed length in this scope'),
    ('c1_route_length', 'std', 'Requires at least two routes with an observed length'),
    ('c1_route_length', 'cv', 'Requires at least two routes and a positive mean length'),
    ('c1_route_length', 'iqr', 'No route with an observed length in this scope'),
    ('c1_route_length', 'p10', 'No route with an observed length in this scope'),
    ('c1_route_length', 'p90', 'No route with an observed length in this scope'),
    ('c1_route_length', 'n_outliers', 'No route with an observed length in this scope'),
    ('c1_route_length', 'n_observed', 'No route with an observed length in this scope'),
    ('c1_route_length', 'groups', 'No route with an observed length in this scope'),
    ('c1_route_length', 'bins', 'No route with an observed length in this scope'),
    ('c2_stops_per_route', 'mean', 'No route with observed stops in this scope'),
    ('c2_stops_per_route', 'median', 'No route with observed stops in this scope'),
    ('c2_stops_per_route', 'std', 'Requires at least two routes with observed stops'),
    ('c2_stops_per_route', 'cv', 'Requires at least two routes and a positive mean stop count'),
    ('c2_stops_per_route', 'iqr', 'No route with observed stops in this scope'),
    ('c2_stops_per_route', 'p10', 'No route with observed stops in this scope'),
    ('c2_stops_per_route', 'p90', 'No route with observed stops in this scope'),
    ('c2_stops_per_route', 'n_outliers', 'No route with observed stops in this scope'),
    ('c2_stops_per_route', 'n_observed', 'No route with observed stops in this scope'),
    ('c2_stops_per_route', 'groups', 'No route with observed stops in this scope'),
    ('c2_stops_per_route', 'bins', 'No route with observed stops in this scope'),
    ('c3_operator_hhi', 'hhi', 'No route with an operator in this scope'),
    ('c3_operator_hhi', 'by_region', 'No route with an operator in this scope'),
    ('bsa2_operator_concentration', 'hhi', 'No route with an operator in this scope'),
    ('bsa2_operator_concentration', 'by_region', 'No route with an operator in this scope'),
    ('c4_urban_rural_routes', 'n_urban', 'No classified route in this région'),
    ('c4_urban_rural_routes', 'n_rural', 'No classified route in this région'),
    ('c4_urban_rural_routes', 'n_mixed', 'No classified route in this région'),
    ('c4_urban_rural_routes', 'n_cross_la', 'No route with stops in a Cerema AOM in this scope'),
    ('c4_urban_rural_routes', 'pct_cross_la', 'No route with stops in a Cerema AOM in this scope'),
    ('c5_length_vs_frequency', 'r', 'Requires at least three routes with length and stop count'),
    ('c5_length_vs_frequency', 'n', 'No route in this scope'),
    ('c7_network_topology', 'n_cross_la', 'No route with stops in a Cerema AOM in this scope'),
    ('c7_network_topology', 'pct_cross_la', 'No route with stops in a Cerema AOM in this scope'),
    ('c7_network_topology', 'mean_length',
     'No route with stops in a Cerema AOM and an observed length in this scope'),
    ('c7_network_topology', 'cross_aom_by_region', 'Published for the national scope only')
), cells AS (
    SELECT s.mode, s.region, s.urban_rural, f.section_id, f.field, f.reason,
           json_extract(c.payload, '$."' || f.field || '"') AS value
    FROM route_scopes s CROSS JOIN fields f
    LEFT JOIN route_computed c ON c.mode = s.mode AND c.region = s.region
        AND c.urban_rural = s.urban_rural AND c.section_id = f.section_id
), flagged AS (
    SELECT *, coalesce(json_type(value), 'NULL') = 'NULL'
              OR regexp_matches(value::VARCHAR, '(^|[\[:,])null([\],}]|$)') AS has_null
    FROM cells
), members AS (
    SELECT mode, region, urban_rural, section_id, field, coalesce(value, 'null'::JSON) AS value
    FROM flagged
    UNION ALL
    SELECT mode, region, urban_rural, section_id, 'unavailable',
           coalesce(to_json(map_from_entries(list((field, reason)) FILTER (WHERE has_null))),
                    '{}'::JSON)
    FROM flagged GROUP BY mode, region, urban_rural, section_id
)
SELECT mode, region, urban_rural, section_id, json_group_object(field, value) AS payload
FROM members GROUP BY mode, region, urban_rural, section_id;
