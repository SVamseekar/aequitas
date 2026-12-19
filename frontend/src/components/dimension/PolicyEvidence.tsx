import type { SectionItem } from '@/api/types'
import { ChartRenderer } from '@/components/charts/ChartRenderer'
import { EvidenceDetails, EvidenceNotes, EvidenceTable, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceText, nestedEvidence } from '@/components/evidence/evidenceFields'
import { evidenceReason } from '@/components/fieldState/fieldState'
import { gaugeObservation, governanceChart, governanceTiers } from './policyEvidenceData'
import { evidenceGroup, evidenceList, groupMetrics, hasScenarioMark, scenarioEvidence } from './scenarioEvidenceFields'
import { ScenarioPlot } from './ScenarioPlot'
import { ScenarioSources } from './ScenarioScreenEvidence'

const operatorId = 'bsa2_operator_concentration'
const hhiDomain: [number, number] = [0, 10000]
const readinessDomain: [number, number] = [0, 100]

function hasGaugeBands(chart: Record<string, unknown>) {
  return Array.isArray(chart.bands) && chart.bands.length > 0
}

export function PolicyEvidence({ section, sections }: { section: SectionItem; sections: SectionItem[] }) {
  const tiers = section.section_id === 'bsa3_tier_distribution'
  const operators = section.section_id === operatorId
  const { stats } = scenarioEvidence(section)
  const concentration = operators ? section : sections.find(row => row.section_id === operatorId)
  const operatorStats = evidenceGroup(concentration?.fields, concentration?.stats)
  const chart = evidenceGroup(section.chart_fields, section.chart_data)
  const unit = evidenceText(stats.read('unit')) ?? evidenceText(chart.read('x_label', 'metric_label')) ??
    (tiers ? 'Count' : operators ? 'HHI' : 'Readiness score (0–100)')
  const coverage = stats.has('programme') || unit.includes('%')
  const title = tiers ? 'Readiness tier distribution' : operators ? 'Operator concentration'
    : evidenceText(stats.read('title', 'programme')) ?? 'Model readiness by region'
  const operatorHeading = evidenceText(operatorStats.read('region_name')) ?? 'Selected scope'
  const hhi = operatorStats.read('hhi')
  const hhiValue = gaugeObservation(hhi)
  const markers = evidenceList(nestedEvidence(chart.fields, '/markers'), chart.record.markers).map(marker => ({
    id: `marker-${marker.index}`, name: evidenceText(marker.read('label')) ?? `Area ${marker.index + 1}`,
    field: marker.read('value'),
  }))
  const rows = tiers ? governanceTiers(section, stats) : operators ? [
    { id: 'selected', name: operatorHeading, field: hhi },
    ...markers.filter(marker => marker.name !== operatorHeading),
  ] : governanceChart(section)
  const hasIndicators = rows.some(row => hasScenarioMark(row.field))
  const selectedGauge = {
    ...section.chart_data, type: 'gauge', title, unit: 'HHI', min: 0, max: 10000, variant: 'ring',
    value: hhiValue, markers: rows.flatMap(row => {
      const value = gaugeObservation(row.field)
      return value === undefined ? [] : [{ label: row.name, value }]
    }),
  }
  const hasGauge = operators && selectedGauge.markers.length > 0 && hasGaugeBands(section.chart_data)
  const scoreUnit = /0[–-]100/.test(unit) ? '/ 100' : unit
  const scoreDigits = coverage ? 1 : 2
  const operatorMetric = { label: 'Operator HHI', field: hhi, unit: '/ 10,000', maxDigits: 1 }
  const metrics = tiers ? [
    ...rows.filter(row => row.id !== 'unclassified').slice(0, 3).map(row => ({ label: row.name, field: row.field })),
    ...groupMetrics(stats, [['n_total', 'Total authorities or areas']]),
  ] : operators ? [operatorMetric]
    : [{ label: coverage ? 'Programme coverage' : 'National readiness score', field: stats.read('national_avg'), unit: scoreUnit, maxDigits: scoreDigits },
      ...(stats.has('value') ? [{ label: 'Regional readiness score', field: stats.read('value'), unit: scoreUnit, maxDigits: scoreDigits }] : []),
      ...(concentration ? [operatorMetric] : [])]
  const selectedHhi = concentration && !operators && !tiers ? {
    ...concentration.chart_data, type: 'gauge', title: 'Selected-scope operator concentration', unit: 'HHI',
    min: 0, max: 10000, variant: 'ring', value: hhiValue,
    markers: hhiValue === undefined ? [] : [{ label: operatorHeading, value: hhiValue }],
  } : null
  const areaType = evidenceText(stats.read('area_type_scope'))
  const areaFlag = stats.read('is_lad_level_unfiltered')
  const allAreaTypes = areaType === 'all' || (areaFlag.state === 'value' && areaFlag.value === true)

  return <div className="network-page policy-evidence">
    {metrics.length > 0 && <div className={`plan-metrics${tiers ? ' plan-metrics-four' : ''}`}>
      {metrics.map(({ label, ...metric }) => <section className="app-panel min-w-0 break-words" key={label}>
        <h2>{label}</h2>
        {metric.field.state === 'null' || metric.field.state === 'partial'
          ? <p className="mt-2"><EvidenceValue {...metric} /></p>
          : <strong><EvidenceValue {...metric} /></strong>}
      </section>)}
    </div>}
    <div className="network-main">
      <section className="app-panel min-w-0">
        <h2>{title}</h2>
        {hasGauge ? <ChartRenderer chartData={selectedGauge} /> : hasIndicators &&
          <ScenarioPlot rows={rows} name={title} unit={unit}
            domain={operators ? hhiDomain : !tiers && /0[–-]100/.test(unit) ? readinessDomain : undefined}
            maxDigits={operators ? 1 : tiers ? undefined : scoreDigits} />}
        {rows.length ? <EvidenceTable name={title} columns={[tiers ? 'Tier' : 'Area', unit]}>
          {rows.map(row => <tr key={row.id}><th scope="row">{row.name}</th>
            <td><EvidenceValue field={row.field} maxDigits={operators ? 1 : tiers ? undefined : scoreDigits} unit={operators ? '/ 10,000' : tiers && unit === 'Count' ? undefined : unit} /></td></tr>)}
        </EvidenceTable> : <p><EvidenceValue field={{ state: 'null', value: null,
          reason: evidenceReason(section.chart_data) ?? evidenceReason(section.stats) ?? 'The selected pack does not supply observations for this exhibit.' }} /></p>}
      </section>
      <aside className="app-panel min-w-0 break-words">
        <h2>{tiers ? 'Tier basis' : operators ? 'Operator context' : 'Readiness basis'}</h2>
        {allAreaTypes ? <p>Source covers all area types in the reported geography.</p>
          : <EvidenceDetails metrics={groupMetrics(stats, [['area_type_scope', 'Area-type scope']])} />}
        <EvidenceDetails metrics={[
          ...groupMetrics(stats, [['tier_basis', 'Classification basis'], ['method', 'Method'], ['programme', 'Programme'],
            ['region_name', 'Source geography'], ['n_aom_scored', 'AOMs scored'], ['n_aom_total', 'AOMs in source'],
            ['top_lad', 'Highest-scored authority or area'], ['top_score', 'Highest readiness score', undefined, { maxDigits: 2 }]]),
          ...(!tiers && concentration ? groupMetrics(operatorStats, [['top_operator', 'Largest operator'], ['top_operator_share', 'Largest operator share', '%', { maxDigits: 1 }]]) : []),
        ]} />
        {selectedHhi && <div className="mt-3">
          <h3>Selected-scope operator concentration</h3>
          {hhiValue !== undefined && (hasGaugeBands(selectedHhi) ? <ChartRenderer chartData={selectedHhi} />
            : <ScenarioPlot rows={[{ id: 'selected', name: operatorHeading, field: hhi }]} name="Selected-scope operator concentration"
              unit="HHI" domain={hhiDomain} maxDigits={1} />)}
          <EvidenceTable name="Selected-scope operator concentration" columns={['Area', 'HHI']}>
            <tr><th scope="row">{operatorHeading}</th><td><EvidenceValue field={hhi} unit="/ 10,000" maxDigits={1} /></td></tr>
          </EvidenceTable>
        </div>}
        {tiers && <p>Tier labels describe the supplied governance classification.</p>}
        {operators && <p>HHI measures concentration of scheduled service across operators.</p>}
      </aside>
    </div>
    <section className="app-panel mt-4 break-words">
      <h2>Source and scope</h2>
      <EvidenceNotes fields={stats.fields} legacy={stats.record} />
      <ScenarioSources group={stats} />
    </section>
  </div>
}
