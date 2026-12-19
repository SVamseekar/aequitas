import type { SectionItem } from '@/api/types'
import { useSections } from '@/api/hooks'
import { ChartRenderer } from '@/components/charts/ChartRenderer'
import {
  AomProvenance, EvidenceDetails, EvidenceSource, EvidenceSources, EvidenceTable, EvidenceValue,
  UnstoredEvidenceSources,
} from '@/components/evidence/EvidenceBlocks'
import { evidenceField, evidenceHasValue, evidenceText, humanFieldName, missingEvidence, sectionMetric } from '@/components/evidence/evidenceFields'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { fieldRecord, fieldText } from '@/components/fieldState/fieldState'
import { BusAppraisal } from './BusAppraisal'
import { ChartInsights } from './ChartInsights'
import { bcrEvidence, economicContext, economyMetrics } from '@/lib/economicPresentation'
import { sectionPresentation } from '@/lib/sectionPresentation'

function FactorRow({ country, name, method }: { country: string; name: string; method: string }) {
  const query = useSections('economic', 'all', 'all', country, '', 'bus')
  const section = query.data?.sections.find(row => row.section_id === 'j2_bcr')
  const ratio = section ? bcrEvidence(section) : undefined
  return <tr>
    <th scope="row">{name}</th><td>{method}</td>
    <td>{query.isPending ? <FieldValue status="loading" />
      : query.isError ? <FieldValue status="error" reason="Could not load the national appraisal." />
        : ratio ? <>
          <div>Central ratio <EvidenceValue field={ratio.central} digits={2} /></div>
          {ratio.range && <div>Sensitivity range <EvidenceValue field={ratio.range} digits={2} /></div>}
        </> : <EvidenceValue field={missingEvidence('No national appraisal is supplied.')} />}
    </td>
  </tr>
}

function EconomicPriorities({ section }: { section: SectionItem }) {
  return <>
    <div className="network-main">
      <section className="app-panel"><h2>Regional investment prioritisation</h2>
        <ChartRenderer chartData={{ ...section.chart_data, title: 'Regional investment prioritisation', order: 'source',
          x_label: 'Investment gap (£ / year)', color_by: 'rank', palette: ['#e9b999', '#d77f52', '#b7532a'] }} />
      </section>
      <aside className="app-panel"><ChartInsights section={section} /><h2>Inputs and interpretation</h2>
        <p>Higher investment gaps indicate greater modelled need.</p>
        <p>England BODS schedules, Census 2021 population and IMD 2025 deprivation context.</p>
      </aside>
    </div>
    <section className="app-panel mt-4"><h2>Current national method availability</h2>
      <p>Current national extracts are shown for each country's appraisal method and price basis.</p>
      <EvidenceTable name="Country appraisal availability" columns={['Country', 'Method context', 'Stored appraisal evidence']}>
        <FactorRow country="england" name="England" method="Green Book / TAG" />
        <FactorRow country="ireland" name="Ireland" method="CAF / PAG" />
        <FactorRow country="netherlands" name="Netherlands" method="MKBA" />
        <FactorRow country="france" name="France" method="Quinet" />
      </EvidenceTable>
    </section>
  </>
}

export function EconomicEvidence({ section }: { section: SectionItem }) {
  const id = section.section_id
  const screen = section.scheme_screen?.fields
  const priority = id === 'j4_investment_priority'
  const carbon = id === 'j3_carbon'
  const metrics = economyMetrics(section)
  const context = economicContext(section)
  const chart = sectionPresentation(section, section.scheme_screen?.scope.country ?? '').chartData
  const primary = metrics[0].field
  const ratio = id === 'j2_bcr' ? bcrEvidence(section) : undefined
  const headlineAvailable = evidenceHasValue(primary) || evidenceHasValue(ratio?.range)
  const showChart = carbon || (evidenceHasValue(primary) && (chart.type !== 'gauge' || primary.state === 'value'))
  const emptyReason = fieldText(chart.empty_reason) ??
    (primary.state === 'null' ? `Appraisal unavailable: ${primary.reason}` : undefined)
  const hasLegacyAppraisal = ['sensitivity', 'scheme_evidence', 'parameter_sources', 'appraisal_source'].some(key => key in section.stats)
  const studyUrl = evidenceText(screen?.['/appraisal_source'])
  const netPublicExpenditure = screen?.['/pv_net_public_expenditure'] ?? section.fields?.['/pv_net_public_expenditure']
  const inputs = Object.entries(section.fields ?? {}).filter(([key]) =>
    /^\/[^/]+$/.test(key) && !['/reason', '/omit_reason', '/empty_reason'].includes(key),
  ).map(([key, field]) => ({ label: humanFieldName(key.slice(1)), field }))
  if (!section.fields) {
    for (const [key, value] of Object.entries(section.stats)) {
      if (value === null || ['string', 'number', 'boolean'].includes(typeof value)) {
        inputs.push({ label: humanFieldName(key), field: sectionMetric(section, key) })
      }
    }
  }
  const assumptions = fieldRecord(section.stats.assumptions)
  const hasEvidencePanel = context.length > 0 || screen || carbon
  const exhibitChart = showChart && Object.keys(chart).length > 0 ? chart
    : !headlineAvailable && !screen && emptyReason ? { empty_reason: emptyReason } : undefined

  if (section.suppressed) return <section className="app-panel"><EvidenceValue field={missingEvidence(
    fieldText(section.stats.omit_reason) ?? fieldText(section.stats.reason) ?? fieldText(chart.empty_reason),
  )} /></section>

  return <div className="network-page economic-evidence">
    <div className="plan-metrics">{metrics.map(({ label, ...row }) => <section className="app-panel" key={label}>
      <h2>{label}</h2>
      {row.field.state === 'value' || row.field.state === 'range'
        ? <strong className="break-words"><EvidenceValue {...row} /></strong>
        : <div><EvidenceValue {...row} /></div>}
    </section>)}</div>
    {priority ? <EconomicPriorities section={section} /> : <>
      <div className={hasEvidencePanel && exhibitChart ? 'network-main' : undefined}>
        {exhibitChart ? <section className="app-panel">
            {carbon && <h2>{fieldText(chart.title) ?? 'Carbon reduction from modal shift'}</h2>}
            <ChartRenderer chartData={exhibitChart} />
          </section> : null}
        {hasEvidencePanel && <aside className="app-panel">
          <h2>{carbon ? 'Carbon inputs and valuation' : 'Inputs and sources'}</h2>
          <EvidenceDetails metrics={context} />
          {evidenceHasValue(netPublicExpenditure) && <p>The ratio uses positive discounted net public expenditure as its denominator for net present value.</p>}
          {studyUrl && <EvidenceSource fallbackUrl={studyUrl} label="Appraisal study" />}
          <EvidenceSources fields={screen} records={['time_method', 'ademe_snapshot', 'incremental_bus_factor', 'avoided_car_evidence']}
            arrays={['car_diversion_sources']} />
          <EvidenceSources fields={section.fields} legacy={section.stats} arrays={['provenance']} records={['source']} />
          <UnstoredEvidenceSources fields={screen} />
        </aside>}
      </div>
      <AomProvenance fields={screen} />
      {(section.appraisal || hasLegacyAppraisal) && <BusAppraisal appraisal={section.appraisal}
        stats={section.appraisal ? undefined : section.stats} />}
    </>}
    {(carbon || priority) && (inputs.length > 0 || Object.keys(assumptions).length > 0) &&
      <details className="app-panel mt-4"><summary>Stored model assumptions and scalar inputs</summary>
        <EvidenceDetails metrics={Object.keys(assumptions).map(key => ({
          label: humanFieldName(key), field: evidenceField(undefined, key, assumptions),
        }))} />
        <EvidenceDetails metrics={inputs} />
      </details>}
  </div>
}
