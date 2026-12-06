import type { DimensionOverview } from "@/api/types"

import { formatPearsonCoefficient } from '@/lib/pearsonPresentation'

export function formatHeadline(dim: DimensionOverview, country = 'england'): string {
  const v = dim.headline_stat.value
  // null = the warehouse has no value for this headline: say so, never show a stand-in 0.
  if (v == null || !Number.isFinite(v)) return "Unavailable"
  if (dim.id === 'correlations') return formatPearsonCoefficient(v, country)
  if (v >= 10000) return v.toLocaleString(undefined, { maximumFractionDigits: 0 })
  if (dim.headline_stat.label.includes("%")) return `${v.toFixed(1)}%`
  if (v < 10) return v.toFixed(v < 1 ? 3 : 1)
  return v.toLocaleString(undefined, { maximumFractionDigits: 1 })
}
