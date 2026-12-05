import type { DimensionOverview } from "@/api/types"

export function formatHeadline(dim: DimensionOverview): string {
  const v = dim.headline_stat.value
  // null = the warehouse has no value for this headline: say so, never show a stand-in 0.
  if (v == null || !Number.isFinite(v)) return "Unavailable"
  if (v >= 10000) return v.toLocaleString(undefined, { maximumFractionDigits: 0 })
  if (dim.headline_stat.label.includes("%")) return `${v.toFixed(1)}%`
  if (v < 10) return v.toFixed(v < 1 ? 3 : 1)
  return v.toLocaleString(undefined, { maximumFractionDigits: 1 })
}
