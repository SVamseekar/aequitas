-- The 400 m grid is a candidate index. The final comparison uses projected
-- Euclidean distance in metres, including stops exactly at 400 m.
CREATE TEMP TABLE area_origin_cells AS
SELECT iris_code, population, x, y,
       floor(x / 400)::INTEGER + dx AS col, floor(y / 400)::INTEGER + dy AS row
FROM area_geography, range(-1, 2) u(dx), range(-1, 2) v(dy) WHERE isfinite(x) AND isfinite(y);

CREATE TEMP TABLE area_service AS
WITH stop_cells AS (
    SELECT *, floor(x / 400)::INTEGER AS col, floor(y / 400)::INTEGER AS row FROM area_stops
), catchments AS (
    SELECT s.mode, a.iris_code, count(*) FILTER (WHERE s.weekday_covered) AS stops,
           sum(s.weekday) AS weekday,
           sum(s.evening) AS evening, sum(s.sunday) AS sunday
    FROM area_origin_cells a JOIN stop_cells s USING (col, row)
    WHERE (a.x - s.x)^2 + (a.y - s.y)^2 <= 160000 GROUP BY s.mode, a.iris_code
), dates AS (
    SELECT d.mode, bool_or(kind = 'weekday') AS weekday, bool_or(kind = 'sunday') AS sunday
    FROM area_feed_dates d SEMI JOIN area_readable_feeds USING (feed)
    WHERE d.day IS NOT NULL GROUP BY d.mode
), counts AS (
    SELECT m.mode, g.*,
           CASE WHEN d.weekday AND isfinite(g.x) AND isfinite(g.y)
                THEN coalesce(c.stops, 0) END AS stops,
           CASE WHEN d.weekday AND isfinite(g.x) AND isfinite(g.y)
                THEN coalesce(c.weekday, 0) END AS weekday,
           CASE WHEN d.weekday AND isfinite(g.x) AND isfinite(g.y)
                THEN coalesce(c.evening, 0) END AS evening,
           CASE WHEN d.sunday AND isfinite(g.x) AND isfinite(g.y)
                THEN coalesce(c.sunday, 0) END AS sunday
    FROM area_geography g CROSS JOIN (VALUES ('bus'), ('all')) m(mode)
    LEFT JOIN catchments c USING (mode, iris_code)
    LEFT JOIN dates d USING (mode)
)
SELECT *, stops > 0 AS covered,
       CASE WHEN population > 0 THEN weekday / population END AS trips_per_capita,
       CASE WHEN population > 0 THEN 1000.0 * stops / population END AS stops_per_1k,
       100.0 * ln(1 + weekday) / ln(1 + greatest(max(weekday) OVER (PARTITION BY mode), 1)) AS sqi
FROM counts;

CREATE TEMP TABLE area_sfca AS
WITH supply AS (
    SELECT *, row_number() OVER () AS stop_key, floor(x / 400)::INTEGER AS col,
              floor(y / 400)::INTEGER AS row
    FROM area_sfca_supply WHERE isfinite(x) AND isfinite(y)
), edges AS (
    SELECT s.stop_key, s.departures, a.iris_code, a.population
    FROM area_origin_cells a JOIN supply s USING (col, row)
    WHERE (a.x - s.x)^2 + (a.y - s.y)^2 <= 160000
), ratios AS (
    SELECT stop_key, bool_and(population IS NOT NULL) AS known,
           max(departures) / nullif(sum(population), 0) AS ratio FROM edges GROUP BY stop_key
), sums AS (
    SELECT iris_code, bool_and(known) AS known, sum(ratio) AS value
    FROM edges JOIN ratios USING (stop_key) GROUP BY iris_code
), raw AS (
    SELECT g.iris_code, coalesce(s.value, 0) AS score,
           CASE WHEN NOT coalesce(isfinite(g.x) AND isfinite(g.y), false)
                    THEN 'missing_or_invalid_origin'
                WHEN g.population = 0 THEN 'zero_population'
                WHEN g.population IS NULL OR NOT coalesce(s.known, true)
                    THEN 'unknown_catchment_population'
           END AS sfca_reason
    FROM area_geography g LEFT JOIN sums s USING (iris_code) WHERE EXISTS (SELECT 1 FROM supply)
), observed AS (
    SELECT iris_code, CASE WHEN sfca_reason IS NULL THEN score END AS score, sfca_reason
    FROM raw
)
SELECT iris_code, score / coalesce(nullif(max(score) OVER (), 0), 1) AS sfca_score_norm,
       sfca_reason
FROM observed;

CREATE TEMP TABLE area_scope_members AS
SELECT s.region AS scope_region, s.urban_rural AS scope_type, a.*
FROM area_scopes s JOIN area_service a
  ON a.mode = s.mode AND (s.region = 'all' OR a.region = s.region)
                    AND (s.urban_rural = 'all' OR a.urban_rural = s.urban_rural);

CREATE TEMP TABLE area_summary AS
WITH observations AS (
    SELECT mode, scope_region AS region, scope_type AS urban_rural, count(*) AS n_iris,
           sum(population) FILTER (WHERE covered IS NOT NULL) AS pop_total,
           sum(CASE WHEN covered THEN population WHEN NOT covered AND population IS NOT NULL
                    THEN 0 END) AS pop_covered,
           sum(CASE WHEN NOT covered THEN population WHEN covered AND population IS NOT NULL
                    THEN 0 END) AS pop_zero_access,
           sum((NOT covered)::INTEGER) FILTER (WHERE population IS NOT NULL) AS n_deserts,
           avg(stops_per_1k) AS stop_density, avg(sqi) AS sqi,
           sum((evening = 0)::INTEGER) AS n_evening_isolated, count(evening) AS n_evening_observed,
           sum((sunday = 0)::INTEGER) AS n_sunday_deserts, count(sunday) AS n_sunday_observed,
           count(decile) AS n_with_fedi, sum(area_km2) AS area_km2
    FROM area_scope_members GROUP BY mode, scope_region, scope_type
)
SELECT s.*, coalesce(o.n_iris, 0) AS n_iris, o.* EXCLUDE (mode, region, urban_rural, n_iris),
       100.0 * pop_covered / nullif(pop_total, 0) AS pct_covered
FROM area_scopes s LEFT JOIN observations o USING (mode, region, urban_rural);

CREATE TEMP TABLE area_equity AS
WITH eligible AS (
    SELECT mode, scope_region AS region, scope_type AS urban_rural, iris_code, decile,
           population, weekday::DOUBLE AS trips, trips_per_capita AS rate
    FROM area_scope_members WHERE trips_per_capita >= 0
), service_order AS (
    SELECT *, coalesce(sum(population) OVER (
        PARTITION BY mode, region, urban_rural ORDER BY rate, iris_code
        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
    ), 0) AS before FROM eligible
), distribution AS (
    SELECT mode, region, urban_rural,
           CASE WHEN count(*) >= 30 AND count(DISTINCT decile) >= 2
                THEN CASE WHEN sum(trips) = 0 THEN 0
                     ELSE sum(trips * (2 * before + population))
                          / (sum(trips) * sum(population)) - 1 END END AS gini
    FROM service_order GROUP BY mode, region, urban_rural
), deciles AS (
    SELECT mode, region, urban_rural, decile, sum(population) AS people,
           sum(trips) AS trips, avg(rate) AS rate
    FROM eligible WHERE decile BETWEEN 1 AND 10 GROUP BY mode, region, urban_rural, decile
), rank_bands AS (
    SELECT *, sum(people) OVER (PARTITION BY mode, region, urban_rural ORDER BY decile) AS high,
           sum(people) OVER (PARTITION BY mode, region, urban_rural) AS total FROM deciles
), deprivation AS (
    SELECT mode, region, urban_rural,
           CASE WHEN count(*) >= 2 THEN
               sum(trips * greatest(0, least(people, high - 0.9 * total)) / people)
               / nullif(sum(trips * greatest(0, least(people, 0.4 * total - high + people))
                            / people), 0) END AS palma,
           CASE WHEN count(*) >= 2 THEN
               2 * sum(trips * (high - people / 2) / total) / nullif(sum(trips), 0) - 1
               END AS concentration_index,
           CASE WHEN count(*) >= 2 THEN
               last(rate ORDER BY decile) / nullif(first(rate ORDER BY decile), 0) END AS ratio,
           CASE WHEN count(*) >= 2 THEN
               list(struct_pack(decile := decile, trips_per_capita := rate) ORDER BY decile)
               END AS by_decile
    FROM rank_bands GROUP BY mode, region, urban_rural
)
SELECT d.*, p.* EXCLUDE (mode, region, urban_rural)
FROM distribution d LEFT JOIN deprivation p USING (mode, region, urban_rural);

CREATE TEMP TABLE area_gap AS
WITH targets AS (
    SELECT mode, median(trips_per_capita) AS target
    FROM area_service GROUP BY mode
), gaps AS (
    SELECT s.mode, s.scope_region AS region, s.scope_type AS urban_rural, t.target,
           count(*) AS n, count(s.trips_per_capita) AS observed,
           sum(greatest(0, t.target - s.trips_per_capita) * s.population)
               FILTER (WHERE s.trips_per_capita IS NOT NULL) AS gap_trips,
           avg(t.target - s.trips_per_capita) FILTER (WHERE s.trips_per_capita < t.target) AS mean_gap,
           count(*) FILTER (WHERE s.trips_per_capita < t.target) AS n_below
    FROM area_scope_members s JOIN targets t USING (mode)
    GROUP BY s.mode, s.scope_region, s.scope_type, t.target
)
SELECT mode, region, urban_rural,
       CASE WHEN n >= 30 AND observed > 0 THEN target END AS target,
       CASE WHEN n >= 30 AND observed > 0 THEN gap_trips END AS gap_trips,
       CASE WHEN n >= 30 AND observed > 0 THEN mean_gap END AS mean_gap,
       CASE WHEN n >= 30 AND observed > 0 THEN n_below END AS n_below
FROM gaps;

CREATE TEMP TABLE area_rankings AS
SELECT mode, urban_rural, field,
       list(struct_pack(code := region, label := label, value := value)
           ORDER BY value DESC, region) FILTER (WHERE value IS NOT NULL) AS ranking,
       list(struct_pack(name := label, value := value)
           ORDER BY value DESC NULLS LAST, region) AS labelled
FROM area_summary s JOIN area_regions r USING (region)
CROSS JOIN LATERAL (VALUES
    ('a2_stop_density', stop_density), ('b1_frequency', sqi),
    ('f6_equitable_regions', pct_covered), ('j4_investment_priority', pop_zero_access)
) t(field, value) WHERE n_iris > 0 GROUP BY mode, urban_rural, field;

CREATE TEMP TABLE area_d7 AS
WITH cells AS (
    SELECT mode, scope_region AS region, scope_type AS urban_rural, decile,
           avg(covered::INTEGER * 100.0) FILTER (WHERE urban_rural = 'urban') AS urban,
           avg(covered::INTEGER * 100.0) FILTER (WHERE urban_rural = 'rural') AS rural
    FROM area_scope_members GROUP BY mode, scope_region, scope_type, decile
)
SELECT mode, region, urban_rural, list([urban, rural] ORDER BY decile) AS matrix
FROM area_scopes s CROSS JOIN generate_series(1, 10) d(decile)
LEFT JOIN cells c USING (mode, region, urban_rural, decile)
GROUP BY mode, region, urban_rural;

CREATE TEMP TABLE area_access AS
WITH sfca AS (
    SELECT mode, scope_region AS region, scope_type AS urban_rural,
           avg(sfca_score_norm) AS sfca_score_norm, count(sfca_score_norm) AS n_sfca_iris
    FROM area_scope_members a LEFT JOIN area_sfca s USING (iris_code)
    GROUP BY mode, scope_region, scope_type
), reach AS (
    SELECT mode, scope_region AS region, scope_type AS urban_rural, dest_type,
           -- Population-weighted (RP 2023), over IRIS with a value and population > 0.
           sum(t_15 * population) FILTER (WHERE t_15 IS NOT NULL AND population > 0)
               / nullif(sum(population) FILTER (WHERE t_15 IS NOT NULL AND population > 0), 0) AS t15,
           sum(t_30 * population) FILTER (WHERE t_30 IS NOT NULL AND population > 0)
               / nullif(sum(population) FILTER (WHERE t_30 IS NOT NULL AND population > 0), 0) AS t30,
           sum(t_45 * population) FILTER (WHERE t_45 IS NOT NULL AND population > 0)
               / nullif(sum(population) FILTER (WHERE t_45 IS NOT NULL AND population > 0), 0) AS t45,
           count(t_15) AS n15, count(t_30) AS n30, count(t_45) AS n45
    FROM area_scope_members a JOIN area_reach r USING (iris_code)
    GROUP BY mode, scope_region, scope_type, dest_type
), reach_json AS (
    SELECT mode, region, urban_rural, json_group_object(dest_type, json_object(
        't_15', json_object('mean', t15, 'n_observed', coalesce(n15, 0),
            'unavailable', json_object('mean', CASE WHEN t15 IS NULL THEN 'No routed observations' END)),
        't_30', json_object('mean', t30, 'n_observed', coalesce(n30, 0),
            'unavailable', json_object('mean', CASE WHEN t30 IS NULL THEN 'No routed observations' END)),
        't_45', json_object('mean', t45, 'n_observed', coalesce(n45, 0),
            'unavailable', json_object('mean', CASE WHEN t45 IS NULL THEN 'No routed observations' END))
    )) AS reach
    FROM area_scopes s CROSS JOIN (VALUES ('jobs'), ('gp'), ('school'), ('hospital'),
                                          ('supermarket')) k(dest_type)
    LEFT JOIN reach r USING (mode, region, urban_rural, dest_type)
    GROUP BY mode, region, urban_rural
)
SELECT r.*, f.sfca_score_norm, coalesce(f.n_sfca_iris, 0) AS n_sfca_iris
FROM reach_json r LEFT JOIN sfca f USING (mode, region, urban_rural);

-- A reason is written only when the value is null or contains a null (a
-- list row or matrix cell). Otherwise the field has no unavailable entry.
CREATE TEMP MACRO area_why(observed, message) AS
    CASE WHEN observed IS NULL
              OR regexp_matches(to_json(observed)::VARCHAR, '(^|[\[:,])null([\],}]|$)')
         THEN message END;

-- Retain unknown values and an explicit per-field basis for nulls. V0 compares
-- this JSON against the corresponding published stats path.
CREATE TEMP TABLE area_section_stats AS
WITH basis AS (
    SELECT s.*, u.pct_covered AS urban_value, r.pct_covered AS rural_value,
           u.pct_covered - r.pct_covered AS gap_pp,
           e.* EXCLUDE (mode, region, urban_rural), g.* EXCLUDE (mode, region, urban_rural),
           a.* EXCLUDE (mode, region, urban_rural), d.matrix,
           CASE WHEN n.pop_total > 0 AND s.pop_total > 0 THEN
               greatest(0, n.pct_covered - s.pct_covered) / 100 * s.pop_total END AS people_gap
    FROM area_summary s
    LEFT JOIN area_summary u ON u.mode = s.mode AND u.region = s.region AND u.urban_rural = 'urban'
    LEFT JOIN area_summary r ON r.mode = s.mode AND r.region = s.region AND r.urban_rural = 'rural'
    LEFT JOIN area_summary n ON n.mode = s.mode AND n.region = 'all' AND n.urban_rural = 'all'
    LEFT JOIN area_equity e ON (e.mode, e.region, e.urban_rural) = (s.mode, s.region, s.urban_rural)
    LEFT JOIN area_gap g ON (g.mode, g.region, g.urban_rural) = (s.mode, s.region, s.urban_rural)
    LEFT JOIN area_access a ON (a.mode, a.region, a.urban_rural) = (s.mode, s.region, s.urban_rural)
    LEFT JOIN area_d7 d ON (d.mode, d.region, d.urban_rural) = (s.mode, s.region, s.urban_rural)
), sections AS (
    SELECT b.mode, b.region, b.urban_rural, section_id, stats
    FROM basis b CROSS JOIN LATERAL (VALUES
        ('a3_walking_distance', json_object(
            'pct_covered', b.pct_covered, 'pop_covered', b.pop_covered, 'pop_total', b.pop_total,
            'reach', b.reach, 'sfca_score_norm', b.sfca_score_norm, 'n_sfca_iris', b.n_sfca_iris,
            'unavailable', json_object(
                'pct_covered', area_why(b.pct_covered, 'No positive population with observed proximity'),
                'pop_covered', area_why(b.pop_covered, 'No observed population and proximity'),
                'pop_total', area_why(b.pop_total, 'No observed population and proximity'),
                'sfca_score_norm', area_why(b.sfca_score_norm, 'No observed 2SFCA in this scope')))),
        ('a4_coverage_equity', json_object('gini', b.gini,
            'unavailable', json_object('gini', area_why(b.gini,
                'Requires at least 30 observed IRIS and two F-EDI deciles')))),
        ('a5_service_deserts', json_object('pop_affected', b.pop_zero_access, 'n_desert_lsoas', b.n_deserts,
            'unavailable', json_object(
                'pop_affected', area_why(b.pop_zero_access, 'No observed population and proximity'),
                'n_desert_lsoas', area_why(b.n_deserts, 'No observed population and proximity')))),
        ('a6_urban_rural_gap', json_object(
            'urban_value', b.urban_value, 'rural_value', b.rural_value, 'gap_pp', b.gap_pp,
            'unavailable', json_object(
                'urban_value', area_why(b.urban_value, 'No observed urban coverage'),
                'rural_value', area_why(b.rural_value, 'No observed rural coverage'),
                'gap_pp', area_why(b.gap_pp, 'Both coverage rates are required')))),
        ('a7_investment_gap', json_object(
            'target', b.target, 'gap_trips', b.gap_trips, 'mean_gap', b.mean_gap,
            'n_below', b.n_below, 'people_gap', b.people_gap,
            'unavailable', json_object(
                'target', area_why(b.target, 'Insufficient observed weekday service'),
                'gap_trips', area_why(b.gap_trips, 'Insufficient observed weekday service'),
                'mean_gap', area_why(b.mean_gap, 'No measured shortfall to the national median'),
                'n_below', area_why(b.n_below, 'Insufficient observed weekday service'),
                'people_gap', area_why(b.people_gap, 'Missing coverage')))),
        ('b2_operating_hours', json_object(
            'pct_evening_isolated', 100.0 * n_evening_isolated / nullif(n_evening_observed, 0),
            'n_evening_isolated', n_evening_isolated, 'n_observed', coalesce(n_evening_observed, 0),
            'unavailable', json_object(
                'pct_evening_isolated', area_why(100.0 * n_evening_isolated / nullif(n_evening_observed, 0),
                                                 'No observed weekday evening service'),
                'n_evening_isolated', area_why(n_evening_isolated, 'No observed weekday evening service')))),
        ('b3_weekend_penalty', json_object(
            'pct_sunday_deserts', 100.0 * n_sunday_deserts / nullif(n_sunday_observed, 0),
            'n_sunday_deserts', n_sunday_deserts, 'n_observed', coalesce(n_sunday_observed, 0),
            'unavailable', json_object(
                'pct_sunday_deserts', area_why(100.0 * n_sunday_deserts / nullif(n_sunday_observed, 0),
                                               'No observed reference Sunday'),
                'n_sunday_deserts', area_why(n_sunday_deserts, 'No observed reference Sunday')))),
        ('d7_deprivation_urban_rural', json_object(
            'n_with_fedi', coalesce(b.n_with_fedi, 0),
            'coverage_by_cell', json_object('values', b.matrix,
                'unavailable', json_object('values', area_why(b.matrix,
                    'A null cell has no observed IRIS for that decile and density class'))))),
        ('f1_gini', json_object('gini', b.gini, 'palma', b.palma,
            'concentration_index', b.concentration_index, 'unavailable', json_object(
                'gini', area_why(b.gini, 'Requires at least 30 observed IRIS and two F-EDI deciles'),
                'palma', area_why(b.palma,
                    'Requires two ranks and positive service in the most deprived 40%'),
                'concentration_index', area_why(b.concentration_index,
                    'Requires two ranks and positive weekday service')))),
        ('f2_disparity_ratio', json_object('ratio', b.ratio, 'by_decile', b.by_decile,
            'unavailable', json_object(
                'ratio', area_why(b.ratio,
                    'Requires two ranks and positive service in the lowest decile'),
                'by_decile', area_why(b.by_decile, 'Requires at least two observed deciles')))),
        ('f5_rural_penalty', json_object('penalty_pp', b.gap_pp,
            'unavailable', json_object('penalty_pp', area_why(b.gap_pp, 'Both coverage rates are required'))))
    ) j(section_id, stats)
), rankings AS (
    SELECT s.mode, s.region, s.urban_rural, k.field, k.local,
           CASE WHEN s.n_iris > 0 AND (s.region = 'all' OR k.local IS NOT NULL)
                THEN r.ranking END AS ranking,
           CASE WHEN s.n_iris > 0 THEN r.labelled END AS labelled
    FROM area_summary s CROSS JOIN LATERAL (VALUES
        ('a2_stop_density', s.stop_density), ('b1_frequency', s.sqi),
        ('f6_equitable_regions', s.pct_covered), ('j4_investment_priority', s.pop_zero_access)
    ) k(field, local)
    LEFT JOIN area_rankings r ON r.mode = s.mode AND r.urban_rural = s.urban_rural AND r.field = k.field
)
SELECT * FROM sections
UNION ALL
SELECT mode, region, urban_rural, field,
       json_object('ranking', ranking, 'by_région', labelled, 'value', local,
                   'unavailable', json_object(
                       'ranking', area_why(ranking, 'No observed regional values'),
                       'by_région', area_why(labelled, 'A région has no observed value'),
                       'value', area_why(local, 'No observed value in this scope')))
FROM rankings;
