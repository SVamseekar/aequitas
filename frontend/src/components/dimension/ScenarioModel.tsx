import type { SectionItem } from '@/api/types'
import { Link } from 'react-router'
import { useFilters } from '@/api/hooks'
import { appPath } from '@/lib/appRoutes'
import { sectionTitle } from '@/lib/constants'
import { EvidenceDetails, EvidenceNotes, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceText, nestedEvidence, type EvidenceMetric } from '@/components/evidence/evidenceFields'
import { BusAppraisal } from './BusAppraisal'
import { ScenarioPopulation } from './ScenarioPopulation'
import { ScenarioSources } from './ScenarioScreenEvidence'
import { evidenceList, groupMetrics, populationEvidence, scenarioEvidence } from './scenarioEvidenceFields'

function ScenarioReferences({ references }: { references: string[] }) {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const search = new URLSearchParams({ region, urban_rural: urbanRural, mode })
  if (pack) search.set('pack', pack)
  return <ul>{references.map(reference => {
    search.set('view', reference)
    return <li key={reference}><Link className="app-text-link" to={{ pathname: appPath(country, 'scenarios'), search: `?${search}` }}>
      {sectionTitle(reference, country) ?? reference}
    </Link></li>
  })}</ul>
}

export function ScenarioModel({ section }: { section: SectionItem }) {
  const { target, stats, screen, screenUnit, currency, legacyAppraisal, appraisal } = scenarioEvidence(section)
  const population = populationEvidence(section)
  const country = section.scheme_screen?.scope.country ?? evidenceText(stats.read('country')) ?? ''
  const tiles = evidenceList(nestedEvidence(section.chart_fields, '/tiles'), section.chart_data.tiles)
  const references = [...new Set(evidenceList(nestedEvidence(stats.fields, '/points_at'),
    Array.isArray(stats.record.points_at) ? stats.record.points_at.map(value => ({ value })) : [])
    .flatMap(item => evidenceText(stats.fields?.[`/points_at/${item.index}`] ?? item.read('value')) ?? []))]
  const modelCostRange = screen.has('opex_eur', 'opex_low_eur', 'opex_high_eur')
    ? screen.range('opex_eur', 'opex_low_eur', 'opex_high_eur')
    : target.has('opex_eur', 'opex_low_eur', 'opex_high_eur') ? target.range('opex_eur', 'opex_low_eur', 'opex_high_eur') : undefined
  const referenceOnly = references.length > 0 && !tiles.length && !population.rows.length &&
    !modelCostRange && !section.appraisal && !Object.keys(legacyAppraisal).length &&
    !Object.keys(target.record).length && !Object.keys(target.fields ?? {}).length

  if (referenceOnly) return <section className="app-panel">
    <h2>Scenario evidence</h2>
    <EvidenceNotes fields={stats.fields} legacy={stats.record} />
    <ScenarioReferences references={references} />
    <ScenarioSources group={stats} />
  </section>
  const tile = (...labels: string[]) => tiles.find(item =>
    labels.includes(evidenceText(item.read('label'))?.toLowerCase() ?? ''),
  )
  const populationTile = tile('population affected')
  const costTile = tile('annual cost', 'annual operating cost')
  const carbonTile = tile('co₂ saved', 'co2 saved')
  const extraTiles = tiles.filter(item => item !== populationTile && item !== costTile && item !== carbonTile)
  const metrics: EvidenceMetric[] = [
    { label: 'Population affected', unit: 'people', field: population.rows[0]?.field ??
      (target.has('population_affected', 'people') ? target.read('population_affected', 'people')
        : populationTile?.read('value') ?? target.read('population_affected')) },
    { label: 'Annual operating cost', unit: (currency && `${currency} million/year`) ?? evidenceText(costTile?.read('unit')),
      field: target.has('estimated_annual_cost_m') ? target.read('estimated_annual_cost_m')
        : costTile?.read('value') ?? target.read('estimated_annual_cost_m') },
    { label: 'CO₂ saved', unit: 'tonnes/year', field: target.has('co2_saving_t_yr') ? target.read('co2_saving_t_yr')
      : carbonTile?.read('value') ?? target.read('co2_saving_t_yr') },
  ]
  const standardMetricsAvailable = [
    Boolean(population.rows.length || populationTile || target.has('population_affected', 'people')),
    Boolean(costTile || target.has('estimated_annual_cost_m')),
    Boolean(carbonTile || target.has('co2_saving_t_yr')),
  ]
  const modelMetrics = extraTiles.length ? [
    ...metrics.filter((_, index) => standardMetricsAvailable[index]),
    ...extraTiles.map(item => ({
      label: evidenceText(item.read('label')) ?? `Model measure ${item.index + 1}`,
      field: item.read('value'), unit: evidenceText(item.read('unit')),
    })),
  ] : metrics
  const context: EvidenceMetric[] = [
    ...(modelCostRange ? [{ label: 'Model annual operating cost range', field: modelCostRange,
      unit: screenUnit ?? (currency && `${currency}/year`) }] : []),
    { label: 'Target definition', field: target.read('scope', 'who') },
    ...groupMetrics(stats, [['model_scope', 'Model scope'], ['area_type_scope', 'Area-type scope'], ['n_paired', 'Paired observations']]),
    ...groupMetrics(target, [['confidence', 'Source confidence'], ['opening_year', 'Opening year'], ['price_year', 'Price year']]),
    ...groupMetrics(screen, [
      ['scoped_iris', 'IRIS in model screen scope'], ['screened_iris', 'IRIS screened'],
      ['schedule_wait_iris', 'IRIS with schedule-wait evidence'], ['complete_cost_scope', 'Complete cost scope'],
    ]),
    { label: 'Benefit–cost ratio', field: target.has('bcr') ? target.read('bcr') : appraisal.read('bcr') },
    { label: 'Passenger time benefit', field: target.has('annual_time_benefit', 'time_benefit_eur')
      ? target.read('annual_time_benefit', 'time_benefit_eur') : appraisal.read('time_benefit'), unit: currency && `${currency}/year` },
  ]
  return <div className="scenario-model">
    <div className="scenario-model-metrics">{modelMetrics.map(({ label, ...metric }, index) =>
      <section className="app-panel break-words" key={index}><h2>{label}</h2>
        {metric.field.state === 'null' || metric.field.state === 'partial'
          ? <p className="mt-2"><EvidenceValue {...metric} /></p>
          : <strong><EvidenceValue {...metric} /></strong>}
      </section>,
    )}</div>
    <ScenarioPopulation population={population} country={country} />
    <section className="app-panel">
      <h2>Scenario summary</h2>
      <h3>{evidenceText(target.read('name')) ?? 'Stored scenario model'}</h3>
      {references.length > 0 && <ScenarioReferences references={references} />}
      <p>Indicative model of the selected cohort. Target population measures the reach of the targeting criterion.</p>
      <EvidenceDetails metrics={context} />
      <EvidenceNotes fields={target.fields} legacy={target.record} />
      <EvidenceNotes fields={stats.fields} legacy={stats.record} />
      <ScenarioSources group={stats} />
      <ScenarioSources group={screen} />
    </section>
    {(section.appraisal || Object.keys(legacyAppraisal).length > 0) &&
      <BusAppraisal stats={legacyAppraisal} appraisal={section.appraisal} />}
  </div>
}
