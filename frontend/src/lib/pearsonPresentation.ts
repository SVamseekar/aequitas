import { finiteObservation, roundDisplay } from './serviceData'

export const pearsonDigits = (country: string) => country === 'ireland' ? 4 : 3
export const pearsonPDigits = (country: string) => country === 'netherlands' ? 3 : 4

export function displayedCoefficient(value: number, country: string): number {
  // These packs published four-place chart coefficients before formatting to three places.
  const source = country === 'netherlands' || country === 'france' ? roundDisplay(value, 4) ?? value : value
  return roundDisplay(source, pearsonDigits(country)) ?? source
}

export function formatPearsonCoefficient(value: unknown, country: string): string {
  return finiteObservation(value) ? displayedCoefficient(value, country).toFixed(pearsonDigits(country)) : String(value)
}

export function formatPearsonProbability(value: unknown, country: string): string {
  if (!finiteObservation(value)) return String(value)
  if (value >= 0 && value < 0.0001) return '< 0.0001'
  const digits = pearsonPDigits(country)
  const rounded = roundDisplay(value, digits) ?? value
  return rounded === 0 ? `< ${(10 ** -digits).toFixed(digits)}` : rounded.toFixed(digits)
}

export function pearsonLabels(stats: Record<string, unknown>, country: string) {
  const { r, strength, direction } = stats
  if (!finiteObservation(r)) return {}
  const displayed = displayedCoefficient(r, country)
  const magnitude = Math.abs(displayed)
  const roundedStrength = magnitude >= 0.9 ? 'very strong' : magnitude >= 0.7 ? 'strong'
    : magnitude >= 0.5 ? 'moderate' : magnitude >= 0.3 ? 'weak' : 'negligible'
  return {
    strength: typeof strength === 'string' ? roundedStrength : undefined,
    direction: typeof direction === 'string' ? (displayed > 0.01 ? 'positive' : displayed < -0.01 ? 'negative' : 'none') : undefined,
  }
}

export function pearsonChartCountry(chartData: Record<string, unknown>): string {
  return typeof chartData.pearson_country === 'string' ? chartData.pearson_country : 'england'
}

/** Keep stored narrative context while formatting its Pearson finding. */
export function formatPearsonNarrative(narrative: string, stats: Record<string, unknown>, country: string): string {
  // Legacy packs place a single coefficient in their key finding, sometimes with a strength after n and p.
  const pattern = /\br\s*=\s*([+-]?\d+(?:\.\d+)?)(?:(\s*\(n\s*=[^\n)]*?,\s*)(very strong|strong|moderate|weak|negligible)(?=\)))?/g
  const singleFinding = [...narrative.matchAll(pattern)].length === 1
  return narrative.replace(pattern, (_match, coefficient: string, detail?: string, strength?: string) => {
    const stated = Number(coefficient)
    const digits = coefficient.split('.')[1]?.length ?? 0
    // Reuse the structured value only when it agrees with the single finding at its original precision.
    const r = singleFinding && finiteObservation(stats.r) && roundDisplay(stats.r, digits) === stated
      ? stats.r : stated
    const label = pearsonLabels({ r, strength }, country).strength
    return `r = ${formatPearsonCoefficient(r, country)}${detail && label ? detail + label : ''}`
  })
}
