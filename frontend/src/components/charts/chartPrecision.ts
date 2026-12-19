import { formatMaxDigits } from '@/lib/serviceData'

export const isHhi = (label: string) => /HHI|10,000/i.test(label)
export const isPercentageMap = (mode: unknown) => mode === 'coverage' || mode === 'desert_rate' || mode === 'reach_rate'

export function hhiBandLabel(min: number, max: number | null): string {
  const lower = formatMaxDigits(min, 1)
  if (max === null) return `Above ${lower}`
  const upper = formatMaxDigits(max, 1)
  return min === 0 ? `Up to ${upper}` : `Above ${lower} to ${upper}`
}
