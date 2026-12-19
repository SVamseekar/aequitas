/**
 * Single source of truth for marketing and UI headline metrics.
 * Sourced from data/audit/ground_truth.json + national section_results
 * (warehouse built 2026-06-14; pack locked 2026-07-19).
 *
 * Do not drift: change only after re-running warehouse / Phase 0 audit.
 */

export const METRICS_CANON = {
  asOf: "2026-07-19",
  warehouseBuiltAt: "2026-06-14",
  trips: 1_752_443,
  tripsDisplay: "1.75M",
  routes: 13_099,
  stops: 274_719,
  lsoas: 33_755,
  population: 56_490_056,
  populationDisplay: "56.5M",
  qualityChecks: 103,
  qualityFails: 0,
  qualityWarns: 14,
  spatialJoinPct: 99.9993,
  gini: 0.5741,
  zeroStopLsoas: 4_245,
  tripleDeprivedLsoas: 612,
  eveningIsolatedLsoas: 5_189,
  eveningIsolatedPct: 15.4,
  sundayDesertLsoas: 6_745,
  sundayDesertPct: 20.0,
  rfR2: 0.472,
  sections: 55, // was marketed as 51
  dimensions: 8,
  filterCombos: 30,
} as const

export type MetricsCanon = typeof METRICS_CANON

/** Gini display: always four decimal places (0.5741). */
export function formatGini(value: number = METRICS_CANON.gini): string {
  return value.toFixed(4)
}

export const PALMA_DEFINITION = "Service share of the least-deprived 10% divided by the service share of the most-deprived 40%."
export const CONCENTRATION_DEFINITION = "Population ranked from most to least deprived. Negative values indicate concentration among more deprived people."

export function formatPalma(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value) ? `${value.toFixed(3)}×` : "Unavailable"
}

export function formatConcentrationIndex(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value)
    ? `${value > 0 ? "+" : ""}${value.toFixed(4)}`
    : "Unavailable"
}

/** One-line scale summary for README / marketing. */
export function scaleLine(): string {
  const m = METRICS_CANON
  return `${m.tripsDisplay} GTFS trips · ${m.routes.toLocaleString("en-GB")} routes · ${m.stops.toLocaleString("en-GB")} stops · ${m.lsoas.toLocaleString("en-GB")} LSOAs (${m.populationDisplay} population)`
}

/** Headline inequality stats for landing / auth branding. */
export function headlineInequalityStats(): ReadonlyArray<{
  label: string
  value: string
  sub: string
}> {
  const m = METRICS_CANON
  return [
    {
      label: "Gini coefficient",
      value: formatGini(m.gini),
      sub: "Bus service inequality",
    },
    {
      label: "Palma ratio",
      value: formatPalma(null),
      sub: PALMA_DEFINITION,
    },
    {
      label: "Evening isolated",
      value: `${m.eveningIsolatedPct.toFixed(1)}%`,
      sub: "of LSOAs",
    },
    {
      label: "Sunday deserts",
      value: `${m.sundayDesertPct.toFixed(1)}%`,
      sub: "of LSOAs",
    },
  ]
}

/** Scale metrics strip (trips / stops / routes / LSOAs). */
export function scaleStats(): ReadonlyArray<{
  label: string
  value: string
  sub: string
}> {
  const m = METRICS_CANON
  return [
    {
      label: "GTFS trips",
      value: m.tripsDisplay,
      sub: m.trips.toLocaleString("en-GB"),
    },
    {
      label: "Bus stops",
      value: m.stops.toLocaleString("en-GB"),
      sub: "active NaPTAN",
    },
    {
      label: "Routes",
      value: m.routes.toLocaleString("en-GB"),
      sub: "BODS unique",
    },
    {
      label: "LSOAs",
      value: m.lsoas.toLocaleString("en-GB"),
      sub: `${m.populationDisplay} population`,
    },
  ]
}

/** Auth page compact stats (3 tiles). */
export function authHeadlineStats(): ReadonlyArray<{
  label: string
  value: string
  note: string
}> {
  const m = METRICS_CANON
  return [
    {
      label: "GINI COEFF",
      value: formatGini(m.gini),
      note: "bus service",
    },
    {
      label: "PALMA RATIO",
      value: formatPalma(null),
      note: PALMA_DEFINITION,
    },
    {
      label: "EVENING ISO",
      value: `${m.eveningIsolatedPct.toFixed(1)}%`,
      note: "of LSOAs",
    },
  ]
}
