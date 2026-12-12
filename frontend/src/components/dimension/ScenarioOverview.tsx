import { Link } from 'react-router'
import type { SectionItem } from '@/api/types'
import { useFilters } from '@/api/hooks'
import { EvidenceDetails, EvidenceNotes, EvidenceSource, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceHasValue, evidenceText, type EvidenceMetric } from '@/components/evidence/evidenceFields'
import SelectedRegionsMap from '@/components/shared/SelectedRegionsMap'
import { COUNTRIES, regionsForCountry, sectionTitle } from '@/lib/constants'
import { appPath } from '@/lib/appRoutes'
import { BusAppraisal } from './BusAppraisal'
import { ScenarioPopulation } from './ScenarioPopulation'
import { DrtBenchmark, ProcurementEvidence, ScenarioSources } from './ScenarioScreenEvidence'
import { groupMetrics, populationEvidence, scenarioEvidence, targetPopulationLabel, topLevelMetrics } from './scenarioEvidenceFields'

export function ScenarioOverview({ section }: { section: SectionItem }) {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const { stats, target, currency, screen, screenUnit, hasScreen, legacyAppraisal, appraisal } = scenarioEvidence(section, country)
  const title = evidenceText(stats.read('title')) ?? evidenceText(target.read('name'))
    ?? sectionTitle(section.section_id, country) ?? 'Stored scenario'
  const primary = ['ps1_freq_restoration', 'ps2_evening_extension'].includes(section.section_id)
  const procurement = section.section_id === 'ps4_franchise' && (screenUnit === 'EUR one-off' ||
    screen.has('procurement_eur', 'procurement_low_eur', 'procurement_high_eur', 'operating_cost_change_eur'))
  const name = COUNTRIES.find(item => item.code === country)?.name ?? country
  const regionName = regionsForCountry(country).find(item => item.code === region)?.name ?? region
  const next = new URLSearchParams({ region, urban_rural: urbanRural, mode })
  if (pack) next.set('pack', pack)
  const access = new URLSearchParams(next)
  access.set('view', 'a3_walking_distance')

  const population = target.read('population_affected', 'people')
  const annual = target.read('estimated_annual_cost_m', 'cost_m')
  const hasAnnual = target.has('estimated_annual_cost_m', 'cost_m')
  const recurring = screen.range('opex_eur', 'opex_low_eur', 'opex_high_eur')
  const hasAnnualBand = screen.has('opex_eur', 'opex_low_eur', 'opex_high_eur')
  const scopedCost = screen.read('value', 'annual_operating_cost_eur')
  const costUnit = screenUnit ?? (currency && `${currency}/year`)
  const bandHeadline = hasAnnualBand && !hasAnnual
  const showScreenHeadline = hasScreen && !hasAnnual && !hasAnnualBand
  const annualHeadline = bandHeadline ? recurring : showScreenHeadline ? scopedCost : annual
  const carbon = target.read('co2_saving_t_yr', 'co2_t')
  const legacyUnit = currency && `${currency} million/year`
  const values: EvidenceMetric[] = [
    { label: targetPopulationLabel(target), field: population, unit: 'people' },
    ...(!procurement ? [{ label: 'Annual operating cost', field: annualHeadline, unit: showScreenHeadline || bandHeadline ? costUnit : legacyUnit }] : []),
    { label: 'CO₂ saved', field: carbon, unit: 'tonnes/year' },
  ]
  const hasAppraisal = section.appraisal || Object.keys(legacyAppraisal).length > 0
  const model = populationEvidence(section)

  return <div className="scenario-overview" data-layout={primary ? 'primary' : 'compact'}>
    <section className="app-panel scenario-headline">
      <h2 className={primary ? undefined : 'sr-only'}>{title}</h2>
      {primary && <p>Indicative scenario based on stored service and population evidence.</p>}
      <div className="scenario-headline-values">{values.map(({ label, ...metric }) =>
        <article key={label} className="min-w-0 break-words">
          <h3>{label}</h3>
          <div className="mt-1 [&_[data-field-state=range]>span]:text-xl! [&_[data-field-state=value]>span]:text-xl!
            [&_[data-field-state=range]>span]:font-semibold [&_[data-field-state=value]>span]:font-semibold">
            <EvidenceValue {...metric} />
          </div>
        </article>,
      )}</div>
    </section>
    {hasScreen && !procurement && <section className="app-panel my-3">
      <h2>Indicative operating evidence</h2>
      <EvidenceDetails metrics={[
        ...(hasAnnualBand && !bandHeadline ? [{ label: 'Annual operating cost range', field: recurring, unit: costUnit }] : []),
        ...(!showScreenHeadline && screen.has('value', 'annual_operating_cost_eur') &&
          (!hasAnnualBand || evidenceHasValue(scopedCost)) ? [{ label: 'Screen operating cost', field: scopedCost, unit: costUnit }] : []),
        ...groupMetrics(screen, [
          ['scoped_iris', 'IRIS in screen scope'], ['below_target_iris', 'IRIS below target'], ['screened_iris', 'IRIS screened'],
          ['schedule_wait_iris', 'IRIS with schedule-wait evidence'], ['iris_without_outturn', 'IRIS without outturn'],
          ['complete_cost_scope', 'Complete cost scope'], ['headway_before_min', 'Baseline headway', 'minutes'],
          ['headway_after_min', 'Target headway', 'minutes'], ['baseline_scheduled_km', 'Baseline scheduled distance', 'km'],
          ['baseline_boardings', 'Baseline boardings', 'journeys/year'], ['added_bus_km', 'Added bus distance', 'km'],
          ['added_vehicle_km', 'Added vehicle distance', 'km'],
          ['additional_trips', 'Additional journeys', 'journeys/year'], ['annual_additional_trips', 'Additional passenger journeys', 'journeys/year'],
          ['covered_additional_trips', 'Additional journeys in the covered cohort', 'journeys/year'],
          ['annual_time_benefit_eur', 'Screen passenger time benefit', costUnit],
          ['covered_annual_time_benefit_eur', 'Passenger time benefit in the covered cohort', costUnit],
          ['generalised_time_change_min', 'Generalised time change', 'minutes'],
          ['net_tonnes_saved', 'Screen net CO₂e saved', 'tonnes/year'], ['annual_carbon_benefit_eur', 'Screen carbon benefit', costUnit],
          ['opening_year', 'Opening year'], ['price_year', 'Price year'],
        ]),
      ]} />
      <EvidenceNotes fields={screen.fields} legacy={screen.record} />
      <EvidenceSource label="Screen appraisal source" fallbackUrl={evidenceText(screen.read('appraisal_source'))} />
      <ScenarioSources group={screen} />
    </section>}
    {section.section_id === 'ps3_drt_rural' && <DrtBenchmark group={hasScreen ? screen : target} />}
    {procurement && <ProcurementEvidence group={screen} fallback={target} />}
    {hasAppraisal && <BusAppraisal stats={legacyAppraisal} appraisal={section.appraisal} />}
    <div className="scenario-detail-layout">
      <div>
        <section className="app-panel">
          <h2>Scenario geography</h2>
          <p>{regionName} · {name}. The map shows the selected boundary.</p>
          <div className="scenario-geography-map"><SelectedRegionsMap country={country} regionA={region} regionB={region}
            nameA={regionName} nameB={regionName} highlight="a" /></div>
          <EvidenceDetails metrics={[
            { label: 'Mapped boundary', field: { state: 'value', value: `${regionName} · ${name}` } },
            { label: 'Scenario target', field: target.read('scope', 'who') },
          ]} />
          <Link className="app-text-link" to={`${appPath(country, 'access')}?${access}`}>Inspect actual stop coverage</Link>
        </section>
        {!primary && <ScenarioPopulation population={model} country={country} />}
      </div>
      <aside>
        {primary && <ScenarioPopulation population={model} country={country} />}
        <section className="app-panel">
          <h2>Assumptions and interpretation</h2>
          <p>Population affected counts people meeting the stored targeting criterion. Use stop coverage for observed access.</p>
          <EvidenceDetails metrics={[
            ...groupMetrics(target, [['confidence', 'Source confidence'], ['price_year', 'Price year'], ['opening_year', 'Opening year'],
              ['annual_additional_trips', 'Additional passenger journeys', 'journeys/year']]),
            { label: 'Passenger time benefit', field: target.has('annual_time_benefit', 'time_benefit_eur', 'time_benefit')
              ? target.read('annual_time_benefit', 'time_benefit_eur', 'time_benefit') : appraisal.read('time_benefit'),
              unit: currency && `${currency}/year` },
            { label: 'Carbon benefit', field: target.has('co2_value', 'carbon_benefit')
              ? target.read('co2_value', 'carbon_benefit') : appraisal.read('carbon_benefit'), unit: currency && `${currency}/year` },
            { label: 'Benefit–cost ratio', field: target.has('bcr') ? target.read('bcr') : appraisal.read('bcr') },
          ]} />
          <EvidenceNotes fields={target.fields} legacy={target.record} />
          {stats.has('note') && <p><EvidenceValue field={stats.read('note')} /></p>}
          <ScenarioSources group={target} /><ScenarioSources group={stats} />
          <Link className="app-text-link" to={`${appPath(country, 'studio')}?${next}`}>Open in network Studio</Link>
        </section>
        <details className="app-panel"><summary>Stored scenario inputs</summary>
          <EvidenceDetails metrics={topLevelMetrics(target, ['id', 'name', 'scope', 'who', 'population_affected', 'people',
            'estimated_annual_cost_m', 'co2_saving_t_yr', 'annual_time_benefit', 'time_benefit_eur', 'co2_value',
            'bcr', 'price_year', 'opening_year', 'confidence', 'reason', 'population_geography'])} />
        </details>
      </aside>
    </div>
  </div>
}
