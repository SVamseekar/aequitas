"""On demand (TAD) routes in a French GTFS feed, by the verifier's own rule.

Spec (task FR-10t), the rule used for Netherlands U-flex trips:

- A trip is on demand when any of its stop_times rows names a pickup or drop-off booking
  rule or sets a pickup/drop-off window, or when every row has pickup_type or
  drop_off_type 2 (phone the agency). Type 3 (ask the driver) never counts. Names are not
  evidence.
- A route (one feed's route_id) is on demand when every one of its reference weekday trips
  with stop_times is on demand. Its Saturday and Sunday trips do not matter.
- An on demand route is not in route_trip_frequency: b4_route_frequency does not count or
  rank it. Every other route section keeps it.
- b4_route_frequency ``on_demand_routes`` lists, per scope, the routes left out that would
  otherwise be ranked: ``route_id`` ("<feed>:<route_id>"), ``route_short_name`` and
  ``reason`` = REASON, ordered by route_id. The list is empty when nothing is left out.
"""

# Optional stop_times.txt columns the rule reads.
PHONE_COLUMNS = ("pickup_type", "drop_off_type")
BOOKING_COLUMNS = (
    "pickup_booking_rule_id",
    "drop_off_booking_rule_id",
    "start_pickup_drop_off_window",
    "end_pickup_drop_off_window",
)
COLUMNS = PHONE_COLUMNS + BOOKING_COLUMNS
REASON = "on_demand_service"


def trip_flags_sql(source: str) -> str:
    """One (trip_id, on_demand) row per trip of a stop_times relation that has COLUMNS."""
    booked = " OR ".join(f"coalesce(trim({col}), '') <> ''" for col in BOOKING_COLUMNS)
    phone = " OR ".join(f"coalesce(trim({col}), '') = '2'" for col in PHONE_COLUMNS)
    return (
        f"SELECT trip_id, bool_or({booked}) OR bool_and({phone}) AS on_demand "
        f"FROM {source} GROUP BY trip_id"
    )
