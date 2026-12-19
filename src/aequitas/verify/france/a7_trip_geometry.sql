INSERT INTO a7_trip_geometry
WITH ordered AS (
    SELECT r.*, lag(sequence) OVER trip_order AS prior_sequence
    FROM area_stop_rows r
    SEMI JOIN area_trip_dates d ON d.trip_id = r.trip_id AND d.weekday
    WHERE r.trip_id BETWEEN ? AND ?
    WINDOW trip_order AS (PARTITION BY r.trip_id ORDER BY sequence NULLS LAST, row_id)
), patterns AS (
    -- Sort a single list so the call fields stay aligned in large feeds.
    SELECT trip_id,
           list(struct_pack(stop_id := stop_id, pickup := boardable, distance := shape_distance,
                            arrival := arrival, departure := departure)
                ORDER BY sequence NULLS LAST, row_id) AS calls,
           bool_and(coalesce(isfinite(sequence) AND sequence >= 0 AND sequence = floor(sequence)
               AND (prior_sequence IS NULL OR sequence > prior_sequence), false)) AS sequences_valid
    FROM ordered GROUP BY trip_id HAVING count(*) > 1
)
SELECT getvariable('area_feed'), p.trip_id, t.route_id, t.route_type,
       r.agency_id, r.route_short_name, r.route_long_name, r.route_desc,
       list_transform(p.calls, call -> call.stop_id),
       list_transform(p.calls, call -> call.pickup),
       list_transform(p.calls, call -> call.distance),
       list_transform(p.calls, call -> call.arrival),
       list_transform(p.calls, call -> call.departure),
       p.sequences_valid, c.shape_id
FROM patterns p JOIN area_trip_modes t ON p.trip_id = t.trip_id AND t.mode = 'all'
JOIN area_clean_trips c ON p.trip_id = c.trip_id
LEFT JOIN area_feed_routes_labels r ON t.route_id = r.route_id
QUALIFY row_number() OVER (PARTITION BY p.trip_id ORDER BY t.route_id) = 1;
