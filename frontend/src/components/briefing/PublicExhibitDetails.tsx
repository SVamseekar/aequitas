import type { SectionItem } from '@/api/types'
import { BusAppraisal } from '@/components/dimension/BusAppraisal'
import { DrtBenchmark, ProcurementEvidence, ScenarioSources } from '@/components/dimension/ScenarioScreenEvidence'
import { groupMetrics, scenarioEvidence, targetPopulationLabel, topLevelMetrics } from '@/components/dimension/scenarioEvidenceFields'
import {
  AomProvenance, EvidenceDetails, EvidenceNotes, EvidenceSource, EvidenceSources,
  EvidenceValue, UnstoredEvidenceSources,
} from '@/components/evidence/EvidenceBlocks'
import { evidenceText, humanFieldName, missingEvidence, sectionMetric } from '@/components/evidence/evidenceFields'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { OnDemandRoutes } from '@/components/service/OnDemandRoutes'
import { evidenceReason, fieldRecord } from '@/components/fieldState/fieldState'
import { economicContext, economyMetrics } from '@/lib/economicPresentation'
import { CONCENTRATION_DEFINITION, PALMA_DEFINITION } from '@/lib/metricsCanon'
import { statLabel } from '@/lib/constants'
import { sectionFields, sectionStatDisplayDigits } from '@/lib/sectionPresentation'
import { formatMaxDigits } from '@/lib/serviceData'
import { formatPearsonCoefficient, formatPearsonProbability } from '@/lib/pearsonPresentation'

const economy = new Set(['j1_economic_value', 'j2_bcr', 'j3_carbon'])
const scenarios = new Set(['ps1_freq_restoration', 'ps2_evening_extension', 'ps3_drt_rural', 'ps4_franchise'])
const sourceRecords = ['source', 'time_method', 'ademe_snapshot', 'incremental_bus_factor', 'avoided_car_evidence']
const sourceArrays = ['cost_sources', 'car_diversion_sources', 'provenance']

function PublicScenarioDetails({ section, country }: { section: SectionItem; country: string }) {
  const { target, screen, currency, hasScreen, screenUnit, stats, legacyAppraisal } = scenarioEvidence(section, country)
  const procurement = screenUnit === 'EUR one-off' || screen.has('procurement_eur', 'procurement_low_eur', 'procurement_high_eur', 'operating_cost_change_eur')
  const band = screen.has('opex_eur', 'opex_low_eur', 'opex_high_eur')
  const costUnit = screenUnit ?? (currency && `${currency}/year`)
  return <>
    <EvidenceDetails metrics={[
      { label: targetPopulationLabel(target), field: target.read('population_affected', 'people'), unit: 'people' },
      { label: 'Targeting basis', field: target.read('scope', 'who') },
      { label: 'CO₂ saved', field: target.read('co2_saving_t_yr', 'co2_t'), unit: 'tonnes/year' },
      ...(!procurement && (!hasScreen || target.has('estimated_annual_cost_m', 'cost_m')) ? [{
        label: 'Annual operating cost', field: target.read('estimated_annual_cost_m', 'cost_m'), unit: currency && `${currency} million/year`,
      }] : []),
    ]} />
    {hasScreen && !procurement && <section>
      <h3>Indicative operating evidence</h3>
      <EvidenceDetails metrics={[
        { label: 'Indicative annual operating cost', field: band
          ? screen.range('opex_eur', 'opex_low_eur', 'opex_high_eur') : screen.read('value', 'annual_operating_cost_eur'), unit: costUnit },
        ...groupMetrics(screen, [
          ['scoped_iris', 'IRIS in screen scope'], ['below_target_iris', 'IRIS below target'],
          ['schedule_wait_iris', 'IRIS with schedule-wait evidence'], ['iris_without_outturn', 'IRIS without outturn'],
          ['complete_cost_scope', 'Complete cost scope'], ['added_bus_km', 'Added bus distance', 'km'],
          ['covered_additional_trips', 'Additional journeys in the covered cohort', 'journeys/year'],
          ['covered_annual_time_benefit_eur', 'Passenger time benefit in the covered cohort', costUnit],
          ['opening_year', 'Opening year'], ['price_year', 'Price year'],
        ]),
      ]} />
      <EvidenceNotes fields={screen.fields} legacy={screen.record} />
      <EvidenceSource label="Screen appraisal source" fallbackUrl={evidenceText(screen.read('appraisal_source'))} />
      <ScenarioSources group={screen} />
    </section>}
    {section.section_id === 'ps3_drt_rural' && <DrtBenchmark group={hasScreen ? screen : target} />}
    {procurement && <ProcurementEvidence group={screen} fallback={target} />}
    {(section.appraisal || Object.keys(legacyAppraisal).length > 0) && <BusAppraisal stats={legacyAppraisal} appraisal={section.appraisal} />}
    <EvidenceNotes fields={target.fields} legacy={target.record} />
    <ScenarioSources group={target} /><ScenarioSources group={stats} />
    <details><summary>Stored scenario inputs</summary><EvidenceDetails metrics={topLevelMetrics(target, [
      'reason', 'id', 'name', 'scope', 'who', 'population_affected', 'people', 'co2_saving_t_yr', 'co2_t', 'estimated_annual_cost_m', 'cost_m', 'population_geography',
    ])} /></details>
  </>
}

export function PublicExhibitDetails({ section, country }: { section: SectionItem; country: string }) {
  const screen = section.scheme_screen?.fields
  const id = section.section_id
  const isEconomic = economy.has(id)
  const gini = id === 'f1_gini'
  const appraisal = fieldRecord(section.stats.appraisal)
  const inputs = !isEconomic && !gini ? sectionFields(section, false, country) : []
  if (scenarios.has(id)) return <PublicScenarioDetails section={section} country={country} />
  if (gini) {
    const giniField = sectionMetric(section, 'gini')
    return <div className="public-topic-primary">
      <h2>Service inequality (Gini)</h2>
      {giniField.state === 'value' ? <strong><EvidenceValue field={giniField} digits={4} /></strong>
        : <p><EvidenceValue field={giniField} digits={4} /></p>}
      <EvidenceDetails metrics={[
        { label: 'Palma ratio', field: sectionMetric(section, 'palma'), digits: 3, unit: '×' },
        { label: 'Concentration index', field: sectionMetric(section, 'concentration_index'), digits: 4 },
      ]} />
      <p>{PALMA_DEFINITION} {CONCENTRATION_DEFINITION}</p>
    </div>
  }
  return <>
    {isEconomic && <EvidenceDetails metrics={[...economyMetrics(section), ...economicContext(section)]} />}
    {inputs.length > 0 && <dl className="network-summary">{inputs.map(({ key, name, group, state }) => {
      const digits = sectionStatDisplayDigits(id, name, country)
      return <div key={key}><dt>{group && `${humanFieldName(group)} · `}{statLabel(name, country)}</dt><dd>
        <FieldValue state={state} format={digits === undefined ? undefined : value => {
          if (name === 'r') return formatPearsonCoefficient(value, country)
          if (name === 'p_value') return formatPearsonProbability(value, country)
          return typeof value === 'number' ? formatMaxDigits(value, digits) : String(value)
        }} />
      </dd></div>
    })}</dl>}
    {!gini && !isEconomic && !screen && !inputs.length && !Object.keys(section.chart_data).length && <p>
      <EvidenceValue field={missingEvidence(evidenceReason(section.stats) ?? 'This exhibit has no stored observations.')} />
    </p>}
    <EvidenceNotes fields={screen} legacy={section.stats} />
    <EvidenceSource fallbackUrl={evidenceText(screen?.['/appraisal_source'])} label="Appraisal study" />
    <EvidenceSources fields={screen} records={sourceRecords} arrays={sourceArrays} />
    <EvidenceSources fields={section.fields} legacy={section.stats} records={['source']} arrays={['provenance']} />
    <AomProvenance fields={screen} />
    <UnstoredEvidenceSources fields={screen} />
    <OnDemandRoutes section={section} />
    {isEconomic && (section.appraisal || Object.keys(appraisal).length > 0) && <BusAppraisal appraisal={section.appraisal} stats={appraisal} />}
  </>
}
