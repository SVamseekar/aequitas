import type { FieldState, SectionItem } from '@/api/types'
import { evidenceHasValue, evidenceNumber, evidenceText, missingEvidence, nestedEvidence } from '@/components/evidence/evidenceFields'
import { sectionTitle } from '@/lib/constants'
import { evidenceGroup, evidenceList, hasScenarioMark, scenarioEvidence, scenarioExhibits, type EvidenceGroup } from './scenarioEvidenceFields'

function sameScope(a: SectionItem, b: SectionItem) {
  const first = a.scheme_screen?.scope
  const second = b.scheme_screen?.scope
  return !first || !second || (first.country === second.country && first.region === second.region &&
    first.urban_rural === second.urban_rural && first.pack === second.pack && first.mode === second.mode)
}

function differs(first: FieldState, second: FieldState) {
  const a = evidenceNumber(first)
  const b = evidenceNumber(second)
  return a !== undefined && b !== undefined && Math.abs(a - b) > 0.05
}

function preferReason(field: FieldState, related: FieldState) {
  return field.state === 'null' && related.state === 'null' && field.reason.startsWith('The selected pack')
    ? related : field
}

function baseUnits(field: FieldState): FieldState {
  if (field.state === 'null') return field
  if (field.state === 'value') {
    return { ...field, value: typeof field.value === 'number' ? field.value * 1e6 : field.value }
  }
  if (field.state === 'range') return { ...field, low: field.low * 1e6, high: field.high * 1e6 }
  return { ...field, value: typeof field.value === 'number' ? field.value * 1e6 : field.value,
    low: field.low == null ? null : field.low * 1e6, high: field.high == null ? null : field.high * 1e6 }
}

export function comparisonData(section: SectionItem, country: string, sources: SectionItem[]) {
  const { stats, screen, currency } = scenarioEvidence(section, country)
  const unit = currency && `${currency}/year`
  const mapped = { ...scenarioExhibits, ...section.scheme_screen?.row_exhibits }
  const details = evidenceList(nestedEvidence(stats.fields, '/rows'), stats.record.rows)
  const summaries = evidenceList(nestedEvidence(stats.fields, '/scenarios'), stats.record.scenarios)
  const screens = evidenceList(nestedEvidence(screen.fields, '/rows'), screen.record.rows)
  const groups = new Map<string, { name?: string; id?: string; exhibit?: string;
    summary?: EvidenceGroup; detail?: EvidenceGroup; screen?: EvidenceGroup }>()
  const relatedSources = sources.filter(source => sameScope(section, source)).map(item => ({ item, ...scenarioEvidence(item, country) }))

  for (const [key, entries] of [['summary', summaries], ['detail', details], ['screen', screens]] as const) {
    for (const row of entries) {
      const id = evidenceText(row.read('section_id', 'id'))
      const name = evidenceText(row.read('name', 'title'))
      const source = relatedSources.find(item => id
        ? item.item.section_id === (mapped[id] ?? id)
        : name && [evidenceText(item.target.read('name')), evidenceText(item.stats.read('title'))].includes(name))
      const exhibit = source?.item.section_id ?? (id ? mapped[id] ?? id : undefined)
      const match = [...groups].find(([, group]) => (exhibit && exhibit === group.exhibit) ||
        (name && name === group.name && (!exhibit || !group.exhibit)))
      const identity = match?.[0] ?? exhibit ?? name
      if (!identity) continue
      const previous = match?.[1]
      groups.set(identity, {
        ...previous, id: previous?.id ?? id, exhibit: previous?.exhibit ?? exhibit,
        name: previous?.name ?? name ?? evidenceText(source?.target.read('name')) ?? evidenceText(source?.stats.read('title')),
        [key]: row,
      })
    }
  }

  const rows = Array.from(groups, ([id, entry]) => {
    const source = relatedSources.find(item => item.item.section_id === entry.exhibit)
    const name = entry.name ?? (entry.exhibit && sectionTitle(entry.exhibit, country)) ?? entry.id ?? id
    const summary = entry.summary ?? entry.detail ?? evidenceGroup(undefined, undefined)
    const detail = entry.detail ?? summary
    const screenRow = entry.screen
    const population = summary.has('population', 'people', 'population_affected')
      ? summary.read('population', 'people', 'population_affected') : detail.read('population_affected', 'people', 'population')
    const detailedPopulation = detail.read('population_affected', 'people', 'population')
    const individual = source?.target.read('population_affected', 'people')
    const conflict = individual && differs(population, individual) ? { population, other: individual, label: 'individual scenario' }
      : differs(population, detailedPopulation) ? { population, other: detailedPopulation, label: 'detailed comparison row' } : undefined
    const hasPopulation = summary.has('population', 'people', 'population_affected') || detail.has('population', 'people', 'population_affected')
    const populationWithReason = preferReason(population, detailedPopulation)
    const comparisonPopulation = conflict ? missingEvidence('Conflicting target population records.')
      : individual ? hasPopulation ? preferReason(populationWithReason, individual) : individual : populationWithReason
    const annual = summary.has('cost_m', 'estimated_annual_cost_m') ? summary.read('cost_m', 'estimated_annual_cost_m')
      : detail.read('estimated_annual_cost_m', 'cost_m')
    const annualReason = detail.has('operating_cost') ? detail.read('operating_cost') : source?.target.read('estimated_annual_cost_m')
    const annualLegacy = annualReason ? preferReason(annual, annualReason) : annual
    const carbon = summary.has('co2_t', 'co2_saving_t_yr') ? summary.read('co2_t', 'co2_saving_t_yr') : detail.read('co2_saving_t_yr', 'co2_t')
    const carbonReason = detail.has('net_tonnes_saved') ? detail.read('net_tonnes_saved') : source?.target.read('co2_saving_t_yr')
    const screenUnit = evidenceText(screenRow?.read('unit'))
    const procurementData = screenRow ?? (detail.has('procurement_eur', 'procurement_low_eur', 'procurement_high_eur') ? detail : undefined)
    const procurement = procurementData && (screenUnit?.toLowerCase().includes('one-off') ||
      procurementData.has('procurement_eur', 'procurement_low_eur', 'procurement_high_eur'))
    const operatingChange = screenRow?.has('operating_cost_change_eur') || detail.has('operating_cost_change_eur')
    const screenCost = screenRow?.range('range', 'low', 'high')
    const useScreen = !!screenRow && !procurement && !operatingChange
    const screenChange = screenRow?.has('operating_cost_change_eur') ? screenRow.read('operating_cost_change_eur') : undefined
    const detailedChange = detail.read('operating_cost_change_eur')
    const detailAppraisal = evidenceGroup(nestedEvidence(detail.fields, '/appraisal'), detail.record.appraisal)
    const detailSource = evidenceText(detail.read('appraisal_source')) ?? evidenceText(detailAppraisal.read('appraisal_source'))
    const reviewedSource = (!screenChange || screenChange.state === 'null') && hasScenarioMark(detailedChange) &&
      detailSource && /^https?:\/\//i.test(detailSource) ? detailSource : undefined
    const annualChange = reviewedSource ? detailedChange : screenChange ??
      (!screenRow || detailedChange.state === 'null' ? detailedChange : missingEvidence())
    const cost = procurement || operatingChange ? annualChange
      : useScreen && screenCost ? screenCost : baseUnits(annualLegacy)
    const costUnit = procurement || operatingChange ? 'EUR/year' : (useScreen ? screenUnit : undefined) ?? unit
    const detailYear = detail.read('price_year')
    const legacyYear = summary.has('price_year') ? preferReason(summary.read('price_year'), detailYear)
      : detail.has('price_year') ? detailYear : stats.read('price_year')
    const priceYear = reviewedSource ? detail.has('price_year') ? detailYear : detailAppraisal.read('price_year')
      : screenRow?.has('price_year') ? screenRow.read('price_year')
      : source ? preferReason(legacyYear, source.target.read('price_year')) : legacyYear
    const openingYear = reviewedSource ? detail.has('operating_cost_opening_year', 'opening_year')
      ? detail.read('operating_cost_opening_year', 'opening_year') : detailAppraisal.read('opening_year')
      : screenRow?.has('operating_cost_opening_year', 'opening_year') ? screenRow.read('operating_cost_opening_year', 'opening_year')
      : summary.has('opening_year') ? summary.read('opening_year')
        : detail.has('opening_year') ? detail.read('opening_year') : screen.read('opening_year')
    const costBasis = [screenRow, detail, summary].find(group => group?.has('comparable', 'basis'))
    const comparabilityGroup = [screenRow, detail, summary].find(group => group?.has('comparable'))
    const comparability = comparabilityGroup?.read('comparable')
    const storedBcr = summary.has('bcr') ? summary.read('bcr') : detail.has('bcr') ? detail.read('bcr') : undefined
    const bcr = storedBcr ? [
      detail.read('bcr'), detailAppraisal.read('bcr'), source?.target.read('bcr'), source?.appraisal.read('bcr'),
    ].reduce<FieldState>((field, related) => related ? preferReason(field, related) : field, storedBcr) : undefined
    const procurementGroup = procurement && procurementData
      ? evidenceGroup({ ...procurementData.fields, '/operating_cost_change_eur': annualChange,
        ...(reviewedSource ? { '/operating_cost_opening_year': openingYear } : {}) }, procurementData.record)
      : undefined
    return {
      id, shortId: entry.id, name, population: comparisonPopulation, conflict,
      cost, costUnit, priceYear, openingYear, screenRow, procurement: procurementGroup, reviewedSource,
      supersededChange: reviewedSource ? screenChange : undefined, comparability,
      comparabilityReason: evidenceText(comparabilityGroup?.read('comparable_reason', 'reason')),
      carbon: carbonReason ? preferReason(carbon, carbonReason) : carbon,
      basis: costBasis?.has('basis') ? costBasis.read('basis') : undefined,
      bcr,
      benefit: summary.has('annual_time_benefit', 'time_benefit_eur', 'time_benefit')
        ? summary.read('annual_time_benefit', 'time_benefit_eur', 'time_benefit')
        : detail.has('annual_time_benefit', 'time_benefit_eur', 'time_benefit')
          ? detail.read('annual_time_benefit', 'time_benefit_eur', 'time_benefit') : undefined,
    }
  })

  const annual = rows.filter(row => !row.procurement)
  const rankings = evidenceList(nestedEvidence(screen.fields, '/ranking'), screen.record.ranking).flatMap(entry => {
    const id = evidenceText(entry.read('section_id', 'id'))
    const row = annual.find(row => id && (row.shortId === id || row.id === (mapped[id] ?? id)))
    const rank = entry.range('rank', 'rank_low', 'rank_high')
    return row && row.comparability?.state === 'value' && row.comparability.value === true &&
      (row.cost.state === 'value' || row.cost.state === 'range') ? [{ row, rank }] : []
  })
  const reportedLowest = stats.read('lowest_cost_per_person_scenario')
  return { rows, annual, rankings, screen, stats, unit, reportedLowest,
    legacyLowestSupported: !rows.some(row => row.conflict || row.procurement) && evidenceHasValue(reportedLowest) }
}
