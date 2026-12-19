# Code Gotchas and Data Quality Traps

Common implementation traps, API quirks, and data-quality gotchas in the Aequitas platform.

**Multi-country:** Waves 5–6 are stamped Done (see `docs/CURRENT_STATE.md` §11). Ireland’s closed mistakes (seed marked live, England nouns, GB map after MapLibre abort, England/BODS export, unknown pack falling back, ticker “England is live”, factory bars, `kpi_tiles` as a “chart”, Insight one-liners, `/economic` empty door) must not be repeated for the Netherlands or France. Full list: [country-sections.md](country-sections.md) — *Ireland mistakes — do not repeat (NL / FR)*.

---

## 1. Data Ingestion & API Gotchas

### NumPy 2.x API Changes
- **Gotcha:** `np.trapz` has been removed in NumPy 2.x.
- **Trap Avoidance:** Always use `np.trapezoid`. To maintain compatibility, use a check like `getattr(np, 'trapezoid', getattr(np, 'trapz', None))` or standard `hasattr` checks.

### GIAS School File Encoding
- **Gotcha:** GIAS (Get Information About Schools) data is encoded in `latin-1` instead of `utf-8`.
- **Trap Avoidance:** Set `encoding='latin-1'` when reading the csv/parquet GIAS files.

### NHS ODS API Pagination
- **Gotcha:** The NHS ODS API pagination offset starts at 1 (not 0).
- **Trap Avoidance:** Always read the `Next-Page` header in responses to confirm if another page of records exists.

### NOMIS BRES Data Suppression
- **Gotcha:** NOMIS BRES (Business Register and Employment Survey) data is suppressed at the LSOA level.
- **Trap Avoidance:** Use the MSOA level instead (`TYPE297`), specifying `date=2023` and `employment_status=1` to query total employment.

---

## 2. Database & Search Gotchas

### DuckDB Connection Locking
- **Gotcha:** DuckDB allows multiple read connections but only one write connection.
- **Trap Avoidance:** The analytics pipeline must have exclusive access to DuckDB when building the database. The FastAPI backend must open the warehouse file in read-only mode (`read_only=True`) to avoid lock-acquisition failures during runtime requests.

### FAISS Character-to-Token Ratios
- **Gotcha:** The RAG index builder uses character proxy metrics (500 characters ≈ 125 tokens) for text chunking.
- **Trap Avoidance:** Keep chunk sizes aligned to character counts rather than assuming strict token mapping to prevent token overflow in Gemini calls.

## 3. France

### GTFS route length

France A7 uses the same ordered trip-length rule as the network, with a Haversine radius of 6,371.0 km.
This radius applies to all France schemes mileage, including A7, PS1 supply, AOM calibration, and IRIS mileage records.

Project the fixed calls in stop order. Each projection must be within 100 m of its stop, and the stop positions must increase in one travel direction. At repeated visits, consider each nearby local projection and choose the ordered sequence with the smallest total squared offset. Use published `shape_dist_traveled` to locate calls when the corresponding shape distances are available in the same units. Reject decreasing distances, equal distances at consecutive calls, and equal shape distances more than 1.11 m apart. Accept a final call beyond the shape distance range only when its stop is less than 11.1 m from the shape end. Geometric matching can use reverse traversal when the distances do not anchor the direction. Sum the Haversine legs between the projected termini, including fractional end legs. [GTFS Schedule Reference](https://gtfs.org/documentation/schedule/reference/#shapestxt) · [MobilityData validator rules](https://gtfs-validator.mobilitydata.org/rules.html#stop_too_far_from_shape)

Use interior `shape_dist_traveled` anchors only when both shape endpoints publish distances.

On equal total squared offset, prefer forward traversal, then the first tied candidate at the final stop and the last tied predecessor at each earlier stop in traversal order.

Round each squared stop offset to a multiple of 2^-20 m² (half to even) before comparing totals. Sums of these multiples are exact in float64. When a shape passes a stop twice, the two offsets are equal in theory. x86-64 and arm64 can compute them a few ULP apart. Without the grid, the Kaggle build at 8272e6c and a Mac run picked different visits on 9 routes. The leg-ratio and speed checks then gave different results. Example: feed 84251 trip 1000637-1005743 had offsets 6.565990958862031 and 6.565990958862035 m². Kaggle published 18.143 km for route 1000031. The Mac rejected the shape and used the 16.237 km stop sequence. The production matcher and the A-ROUTE verifier use the same grid.

Keep the 0.5× stop-path lower check and apply the route-type speed ceiling to every leg with a scheduled interval. A leg may exceed 3× its stop gap if both published anchors are within 100 m of their stops, each stop projects within 11.1 m along its corresponding visit, and the leg passes the speed check. At a trimmed terminus, check the along-track overrun on the incident segment before clipping the projection to the trip endpoint. This preserves the measured 10.161 km for CTA-132 and 10.091 and 10.756 km for the two Modane–Valfréjus directions. Other legs retain the 3× check. The existing exception applies to two-call loops whose stops are within 100 m when the traversed geometry has no immediate retrace. A return within 1.11 m of the inbound edge counts as a retrace, including a turnaround connector within that tolerance. A loop above 3× with missing times still needs usable published distances at both calls. The original 39597 parking loop measures 170.811 m. An unanchored synthetic excursion wider than the retrace tolerance can still pass the loop and speed checks. This is an accepted limit of the rule. Use real feed evidence in further reviews. A shape that fails falls back to the ordered stop sequence. A trip with a blank shape ID uses its stop sequence even if orphan shapes are present, as in 79847 PEGAZ. [MobilityData speed rule](https://gtfs-validator.mobilitydata.org/rules.html#fast_travel_between_consecutive_stops)

Read scheduled times as MobilityData `StopTimeTravelSpeedValidator.getTimeBetweenStops` does, because timetables are often rounded to the minute. For each leg, take the next arrival minus the previous departure. If that gap is 0 s or less, use 60 s. Else, if both times are whole minutes, add 60 s. Else use the gap. A shape is too fast when one leg's shape km exceeds the route-type ceiling over that time. The far test follows `fast_travel_between_far_stops`: for every run of two or more consecutive legs that covers more than 10 km of shape, sum the shape km and time the run from its first departure to its last arrival with the same rule. Reject when the summed km exceed the ceiling over that time. The ceilings are unchanged. A missing time gives no speed test for that leg or run. Before this rule, a 0 s leg counted as infinite speed. Tisséo feed 81678 lost its shape on 2,326,051 of 2,852,415 annual runs (−11% km). [MobilityData validator source](https://github.com/MobilityData/gtfs-validator/blob/master/main/src/main/java/org/mobilitydata/gtfsvalidator/validator/StopTimeTravelSpeedValidator.java) · [far stops rule](https://gtfs-validator.mobilitydata.org/rules.html#fast_travel_between_far_stops)

Geometric matching shortlists up to 128 nearby segments per segment-length group and includes their incident neighbors for projections onto vertices. If the offset bound leaves open a better or tied ordered match, the matcher checks the full 100 m window. A local benchmark on an 80 m line with calls 10 m off the line doubled 8,000 vertices and 400 calls to 16,000 and 800. The five-run geometric median went from 35.3 to 76.5 ms (2.17×), including index construction. The projected positions and rejection reasons matched round 3 on 27 fixture calls and 400 randomized cases.

The version-13 trip scan cache stores `shape_km`, `shape_rejected` and the nullable `shape_rejection_reason`. The public route schema has `weekday_length_km`, `weekday_stop_count` and `weekday_cross_aom` for the weekday audit and the scan caches `weekday_stops.parquet`. These weekday fields scope comparisons to the same trips as the signed worksheets. Detailed rejection reasons belong to trips because a single route can contain accepted shapes and multiple rejected shapes.

Compared with round 4, the read-only two-thread DuckDB replay found 1 band change across 155 evaluable routes sampled from 78 installed feeds. The stratified point estimate is 5 of 24,763 national all-mode routes, including when restricted to routes with matching installed trip counts. The one mover was `83114:CARSxREGIONxLOIRE:Line:1003557:LOC` (8.985 to 2.847 km). Feed ownership and reference date selection are approximations.

The warehouse `routes` and `route_geometries` can publish changed values for `length_km`, `length_source`, `has_geometry`, `weekday_length_km` and `n_shape_trips_rejected`. The geography-free intermediate also exposes `shape_km`. Affected network diagnostics are `route_length_km`, `length_sources`, `n_routes_no_length` and `n_routes_shape_rejected`. Length distributions, topology, stop-count correlations, route clustering and scheme route-length fallbacks consume these lengths. The shape check leaves trip ownership, stop sets and route scope intact. Malformed shape rows retain the stop-sequence fallback. A feed recovered from a prior shape-only scan failure can change `feeds_failed` and the resulting aggregate route counts. The national worksheet rerank used raw extracts and did not rebuild the warehouse.
