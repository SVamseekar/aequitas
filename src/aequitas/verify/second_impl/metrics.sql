CREATE OR REPLACE TEMP VIEW second_areas AS
WITH observed AS (
    SELECT a.*, CASE WHEN getvariable('proximity_available') AND isfinite(a.lat)
                           AND isfinite(a.lon) THEN coalesce(p.nearby_stops, 0) END AS nearby,
           CASE WHEN getvariable('service_available') THEN coalesce(n.weekday, p.weekday, 0)
                END AS weekday,
           CASE WHEN getvariable('service_available') THEN coalesce(n.evening, p.evening, 0)
                END AS evening,
           CASE WHEN getvariable('service_available') THEN
                CASE WHEN getvariable('country') = 'england' THEN coalesce(n.quality, 0) END
                END AS england_quality,
           CASE WHEN getvariable('service_available') THEN
                CASE WHEN getvariable('country') = 'england' THEN coalesce(n.evening_served, false)
                     ELSE coalesce(p.evening, 0) > 0 END END AS evening_served
    FROM source_areas a LEFT JOIN radius_counts p USING (area_id)
    LEFT JOIN england_service n USING (area_id)
)
SELECT *, CASE WHEN weekday IS NULL THEN NULL
               WHEN getvariable('country') = 'england' THEN england_quality
               ELSE ln(1 + weekday) / ln(1 + greatest(max(weekday) OVER (), 1)) END AS quality,
       CASE WHEN population > 0 THEN 1000 * coalesce(correlation_stops, nearby) / population
            WHEN coalesce(correlation_stops, nearby) IS NOT NULL THEN 0 END AS stop_rate
FROM observed;

CREATE OR REPLACE TEMP VIEW second_national AS
SELECT count(*) AS area_count, sum(population) AS total_population,
       sum(CASE WHEN nearby > 0 THEN population WHEN nearby = 0 THEN 0 END)
           AS population_within_400m,
       avg(evening_served::DOUBLE) AS evening_share, avg(quality) AS weekday_quality,
       CASE WHEN regr_count(stop_rate, deprivation) >= 3
            AND stddev_pop(stop_rate) > 0 AND stddev_pop(deprivation) > 0
            AND isfinite(corr(stop_rate, deprivation)) THEN corr(stop_rate, deprivation)
            END AS deprivation_service_r
FROM second_areas;

CREATE OR REPLACE TEMP VIEW second_score AS
SELECT 100 * sum(weight * least(1, greatest(0, term))) / nullif(sum(weight), 0) AS value
FROM second_national,
LATERAL (VALUES
    (0.40, population_within_400m / nullif(coalesce(getvariable('score_population'),
                                                   total_population), 0)),
    (0.25, evening_share), (0.20, weekday_quality),
    (0.15, 1 - abs(deprivation_service_r))
) components(weight, term)
WHERE term IS NOT NULL;

CREATE OR REPLACE TEMP VIEW second_equity AS
WITH eligible AS (
    SELECT area_id, decile, weekday::DOUBLE AS trips, population,
           weekday / population AS rate
    FROM second_areas WHERE population > 0 AND weekday >= 0
), service_order AS (
    SELECT *, coalesce(sum(population) OVER (ORDER BY rate, area_id ROWS BETWEEN
                    UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS before
    FROM eligible
), gini AS (
    SELECT CASE WHEN count(*) = 0 THEN NULL WHEN sum(trips) = 0 THEN 0
                ELSE sum(trips * (2 * before + population))
                     / (sum(trips) * sum(population)) - 1 END AS gini
    FROM service_order
), rank_groups AS (
    SELECT decile, sum(population) AS people, sum(trips) AS trips
    FROM eligible WHERE decile BETWEEN 1 AND 10 GROUP BY decile
), rank_bands AS (
    SELECT *, sum(people) OVER (ORDER BY decile) AS upper, sum(people) OVER () AS total
    FROM rank_groups
), deprivation AS (
    SELECT CASE WHEN count(*) >= 2 THEN
        sum(trips * greatest(0, least(people, upper - 0.9 * total)) / people)
        / nullif(sum(trips * greatest(0, least(people, 0.4 * total - upper + people))
                           / people), 0) END AS palma,
        CASE WHEN count(*) >= 2 THEN
        2 * sum(trips * (upper - people / 2) / total) / nullif(sum(trips), 0) - 1
        END AS concentration_index
    FROM rank_bands
)
SELECT * FROM gini CROSS JOIN deprivation;
