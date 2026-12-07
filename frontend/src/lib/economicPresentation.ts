import type { FieldState, SectionItem } from '@/api/types'
import {
  evidenceField, evidenceHasValue, evidenceNumber, evidenceText, missingEvidence, nestedEvidence, sectionMetric,
  type EvidenceMetric,
} from '@/components/evidence/evidenceFields'
import { fieldRecord, fieldText } from '@/components/fieldState/fieldState'

function sectionCurrency(section: SectionItem) {
  const currency = evidenceText(sectionMetric(section, 'currency'))
  if (currency) return currency
  const screenUnit = evidenceText(section.scheme_screen?.fields['/unit'])
  const priceUnit = evidenceText(sectionMetric(section, 'carbon_price_unit'))
  const nativeUnit = evidenceText(sectionMetric(section, 'unit')) ?? fieldText(section.chart_data.unit)
  const unitCurrency = [screenUnit, priceUnit, nativeUnit].map(unit =>
    unit?.startsWith('£') ? 'GBP' : unit?.startsWith('€') ? 'EUR' : unit?.match(/^(EUR|GBP)\b/)?.[1],
  ).find(Boolean)
  if (unitCurrency) return unitCurrency
  const country = section.scheme_screen?.scope.country ?? evidenceText(sectionMetric(section, 'country'))
  if (country) return country === 'england' ? 'GBP' : 'EUR'
  // Archived domestic exhibits have pound-denominated appraisal fields without currency metadata.
  return !section.fields || section.section_id === 'j4_investment_priority' ? 'GBP' : undefined
}

function headline(section: SectionItem, key: string, screenKey = '/value') {
  const primary = sectionMetric(section, key)
  const scoped = section.scheme_screen?.fields[screenKey]
  // Published section results can retain reviewed observations that a screen does not supply.
  if (scoped && (scoped.state !== 'null' || !evidenceHasValue(primary))) return scoped
  return primary
}

function bcrInterval(section: SectionItem): FieldState | undefined {
  const screen = section.scheme_screen?.fields
  const typed = screen?.['/bcr_range'] ?? screen?.['/bcr']
  if (typed && typed.state !== 'value') return typed
  const fields = section.fields
  const primary = fields?.['/bcr_range'] ?? fields?.['/bcr']
  if (primary?.state === 'range' || primary?.state === 'partial') return primary
  const cases = fieldRecord(section.stats.sensitivity)
  const endpoint = (name: 'low' | 'high') => {
    const pointer = `/sensitivity/${name}/bcr`
    return section.appraisal?.fields[pointer] ?? fields?.[pointer] ??
      (name in cases ? evidenceField(undefined, 'bcr', fieldRecord(cases[name])) : undefined)
  }
  const lowField = endpoint('low')
  const highField = endpoint('high')
  const low = evidenceNumber(lowField)
  const high = evidenceNumber(highField)
  if (low === undefined && high === undefined) return undefined
  const reason = Array.from(new Set([lowField, highField].flatMap(field =>
    field && 'reason' in field ? [field.reason] : [],
  ))).join(' ')
  if (low !== undefined && high !== undefined) {
    const bounds = { low: Math.min(low, high), high: Math.max(low, high) }
    return reason ? { state: 'partial', ...bounds, value: null, reason } : { state: 'range', ...bounds }
  }
  return {
    state: 'partial', value: low ?? high ?? null, low: null, high: null,
    reason: reason || 'Only one sensitivity case is supplied.',
  }
}

export function bcrEvidence(section: SectionItem) {
  const field = headline(section, 'bcr')
  return {
    central: field.state === 'range' ? missingEvidence('The selected pack supplies a sensitivity range for this ratio.') : field,
    range: bcrInterval(section) ?? (field.state === 'range' ? field : undefined),
  }
}

export function economyMetrics(section: SectionItem): EvidenceMetric[] {
  const stats = section.stats
  const screen = section.scheme_screen?.fields
  const currency = sectionCurrency(section)
  const symbol = currency === 'GBP' ? '£' : currency === 'EUR' ? '€' : currency ? currency + ' ' : ''
  const metric = (key: string, label: string, format: Partial<Omit<EvidenceMetric, 'label' | 'field'>> = {}): EvidenceMetric =>
    ({ label, field: sectionMetric(section, key), ...format })
  const money = (key: string, label: string, unit: string, digits: number, divisor = 1) =>
    metric(key, label, { prefix: symbol, unit, digits, divisor })
  const scopedMetric = (key: string, label: string, unit?: string, digits?: number): EvidenceMetric[] => {
    const field = screen?.[`/${key}`]
    return field ? [{ label, field, unit, digits }] : []
  }
  switch (section.section_id) {
    case 'j1_economic_value': {
      const field = headline(section, 'annual_benefit')
      return [
        screen && field === screen['/value']
          ? { label: 'Annual passenger time benefit', field, unit: evidenceText(screen['/unit']) ?? (currency && `${currency}/year`), digits: 2 }
          : { ...money('annual_benefit', 'Annual passenger time benefit', 'million / year', 1, 1e6), field },
        ...scopedMetric('covered_annual_time_benefit_eur', 'Covered-cohort annual passenger time benefit', 'EUR/year', 2),
        metric('n_trips', 'Additional passenger journeys', { unit: 'million / year', divisor: 1e6, digits: 1 }),
        money('vot', 'Value of time', 'per hour', 2),
      ]
    }
    case 'j2_bcr': {
      const { central, range } = bcrEvidence(section)
      const pvSource = screen?.['/pv_costs']
      const rows: EvidenceMetric[] = [
        { label: 'Benefit-cost ratio', field: central, digits: 2 },
        ...(range ? [{ label: 'BCR sensitivity range', field: range, digits: 2 }] : []),
        pvSource && (evidenceHasValue(pvSource) || !evidenceHasValue(sectionMetric(section, 'investment_m')))
          ? { label: 'Present value of costs', field: pvSource, unit: currency, digits: 2 }
          : money('investment_m', 'Present value of costs', 'million', 1),
      ]
      const years = sectionMetric(section, 'appraisal_years')
      if (evidenceHasValue(years) && [central, range, sectionMetric(section, 'time_benefit'), sectionMetric(section, 'pv_benefits')].some(evidenceHasValue)) {
        rows.push({ label: 'Appraisal period', field: years, unit: 'years', digits: 0 })
      }
      return rows
    }
    case 'j3_carbon': {
      const tonnes = headline(section, 'co2_saving_tonnes')
      const amount = headline(section, 'co2_value_k', '/annual_carbon_benefit_eur')
      return [
        { label: 'Net CO₂ saved', field: tonnes, unit: 'tCO₂e/year', digits: 1 },
        money('carbon_price', 'Carbon price (source)', 'per tCO₂e', 2),
        screen && (amount === screen['/annual_carbon_benefit_eur'])
          ? { label: 'Indicative carbon value', field: amount, unit: 'EUR/year', digits: 2 }
          : { ...money('co2_value_k', 'Indicative carbon value', 'thousand / year', 2), field: amount },
        ...scopedMetric('net_tonnes_saved', 'Net emissions sensitivity', 'tCO₂e/year', 1),
        ...scopedMetric('net_carbon_value_eur', 'Carbon value sensitivity', 'EUR/year', 2),
      ]
    }
    default:
      return [
        money('national_avg', 'Average investment gap', 'per year', 2),
        { label: 'Measure', field: { state: 'value', value: fieldText(stats.unit) ?? 'Annual investment gap' } },
      ]
  }
}

export function economicContext(section: SectionItem): EvidenceMetric[] {
  const scoped = section.scheme_screen?.fields
  const currency = sectionCurrency(section)
  const observed = (key: string) => section.fields?.[`/${key}`] ?? (key in section.stats ? sectionMetric(section, key) : undefined)
  const optional = (key: string, label: string, unit?: string, digits?: number): EvidenceMetric[] => {
    const field = scoped?.[`/${key}`] ?? observed(key)
    return field ? [{ label, field, unit, digits }] : []
  }
  const year = (key: string, label: string) => optional(key, label, undefined, 0).map(metric => ({ ...metric, grouping: false }))
  const years = [...year('opening_year', 'Opening year'), ...year('price_year', 'Price year')]
  if (section.section_id === 'j1_economic_value') {
    return [...years, ...optional('schedule_wait_iris', 'IRIS with scheduled waiting inputs'),
      ...optional('generalised_time_change_min', 'Generalised time change', 'minutes'),
      ...optional('time_method', 'Time benefit method')]
  }
  if (section.section_id === 'j2_bcr') {
    return [...years, ...optional('pv_benefits', 'Present value of benefits', currency, 2),
      ...optional('pv_net_public_expenditure', 'Present value of net public expenditure', currency, 2),
      ...optional('vfm_band', 'Value for money category'), ...optional('bcr_basis', 'Ratio basis')]
  }
  if (section.section_id === 'j3_carbon') {
    const covered = nestedEvidence(scoped, '/covered_avoided_car')
    const vehicleFactors = nestedEvidence(section.fields, '/factors_kg_per_vehicle_km')
    const byVehicle = 'factors_kg_per_vehicle_km' in section.stats || Object.keys(vehicleFactors).length > 0
    const factors = byVehicle ? vehicleFactors : nestedEvidence(section.fields, '/factors_g_per_pkm')
    const rawFactors = fieldRecord(byVehicle ? section.stats.factors_kg_per_vehicle_km : section.stats.factors_g_per_pkm)
    const factorUnit = byVehicle ? 'kgCO₂e/vehicle-km' : 'gCO₂e/passenger-km'
    const factor = (key: string, label: string): EvidenceMetric[] => key in rawFactors || factors[`/${key}`]
      ? [{ label, field: evidenceField(factors, key, rawFactors), unit: factorUnit }] : []
    return [...years, ...year('carbon_valuation_year', 'Carbon valuation year'),
      ...optional('modal_shift_trips', 'Modelled modal-shift trips', 'trips/year'),
      ...optional('car_vehicle_km_avoided', 'Avoided car travel', 'vehicle-km/year'),
      ...optional('avoided_car_km', 'Avoided car travel sensitivity', 'vehicle-km/year'),
      ...optional('incremental_bus_vehicle_km', 'Additional bus travel', 'vehicle-km/year'),
      ...optional('incremental_bus_co2_tonnes', 'Additional bus emissions', 'tCO₂e/year'),
      ...optional('gross_bus_tonnes', 'Gross bus emissions', 'tCO₂e/year'),
      ...optional('avoided_car_tonnes', 'Avoided car emissions sensitivity', 'tCO₂e/year'),
      ...optional('car_trips_replaced', 'Car trips replaced sensitivity', 'trips/year'),
      ...optional('diversion_caveat', 'Modal shift method'),
      ...factor('bus', 'Bus emissions factor'), ...factor('car', 'Car emissions factor'),
      ...(covered['/avoided_car_km'] ? [{ label: 'Covered-cohort avoided car travel', field: covered['/avoided_car_km'], unit: 'vehicle-km/year' }] : []),
      ...(covered['/avoided_car_tonnes'] ? [{ label: 'Covered-cohort avoided car emissions', field: covered['/avoided_car_tonnes'], unit: 'tCO₂e/year' }] : []),
    ]
  }
  return []
}
