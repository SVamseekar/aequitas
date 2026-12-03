CREATE OR REPLACE TEMP TABLE reference_dates AS
WITH peak AS (
    SELECT kind, first(day ORDER BY trips DESC, day) AS day
    FROM eligible_days GROUP BY kind
)
SELECT k.kind, CASE WHEN o.day IS NOT NULL THEN exact.day
                   ELSE coalesce(national.day, peak.day) END AS day
FROM (VALUES ('weekday'), ('saturday'), ('sunday')) k(kind)
LEFT JOIN date_overrides o USING (kind)
LEFT JOIN days_with_service exact ON exact.day = o.day
LEFT JOIN national_dates n ON n.kind = k.kind
LEFT JOIN eligible_days national ON national.day = n.day
LEFT JOIN peak ON peak.kind = k.kind;

CREATE OR REPLACE TEMP VIEW selected_services AS
SELECT d.kind AS day_type, c.service_id
FROM reference_dates d
JOIN regular_service c ON day BETWEEN starts AND ends AND flags[dayofweek(day) + 1] = '1'
ANTI JOIN exceptions e ON e.service_date = d.day AND e.service_id = c.service_id
UNION
SELECT d.kind, e.service_id FROM reference_dates d
JOIN exceptions e ON d.day = e.service_date AND e.kind = 1;

CREATE OR REPLACE TEMP VIEW selected_trips AS
SELECT t.trip_id, coalesce(bool_or(s.day_type = 'weekday'), false) AS weekday,
       coalesce(bool_or(s.day_type = 'sunday'), false) AS sunday
FROM feed_trips t LEFT JOIN selected_services s USING (service_id)
WHERE NOT getvariable('bus_only') OR t.route_id IN (
    SELECT route_id FROM route_modes WHERE mode IN (3, 11) OR mode BETWEEN 700 AND 799
)
GROUP BY 1;
