import { Link, useSearchParams } from 'react-router'
import { useSections } from '@/api/hooks'
import { ChartRenderer } from '@/components/charts/ChartRenderer'
import { Markdown } from '@/components/shared/Markdown'
import { DIMENSION_API_IDS, sectionTitle } from '@/lib/constants'
import { EVIDENCE_VIEWS } from '@/lib/evidenceViews'
import type { CountryCode } from '@/lib/briefingCatalog'
import { canonicalExhibitId, scopedExhibits } from '@/lib/uniqueExhibits'
import { ScenarioComparison } from '@/components/dimension/ScenarioComparison'
import { bcrEvidence } from '@/lib/economicPresentation'
import { formatPearsonNarrative } from '@/lib/pearsonPresentation'
import { sectionPresentation } from '@/lib/sectionPresentation'
import { evidenceReason } from '@/components/fieldState/fieldState'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { missingEvidence } from '@/components/evidence/evidenceFields'
import { AccessSupportingEvidence } from '@/components/access/AccessSupportingEvidence'
import { PublicExhibitDetails } from './PublicExhibitDetails'
import { PackVerification } from './PackVerification'
import { briefingScope, currentNetworkSearch } from './briefingScope'

export function PublicTopicEvidence({ slug, country }: { slug: string; country: CountryCode }) {
  const dimension = DIMENSION_API_IDS[slug]
  const [params] = useSearchParams()
  const { region, urbanRural, pack, mode } = briefingScope(params)
  const query = useSections(dimension, region, urbanRural, country, pack, mode)
  const requested = canonicalExhibitId(dimension, params.get('exhibit'))
  const sections = scopedExhibits(dimension, query.data?.sections ?? [], urbanRural)
  const defaultId = EVIDENCE_VIEWS[dimension]?.[0]?.sections[0]
  const selected = requested ? sections.find(section => section.section_id === requested)
    : sections.find(section => section.section_id === defaultId) ?? sections[0]
  const scope = query.data?.scope
  const appliedMode = scope ? scope.mode : mode
  const network = appliedMode === 'all' ? 'All public transport' : appliedMode === 'bus' ? 'Bus' : 'Registered network'
  const scopeText = [country, region, urbanRural, scope?.pack ?? (pack || 'Current registered network'), network].join(' · ')
  if (query.isPending) return <p className="public-topic-evidence"><FieldValue status="loading" reason="Loading selected country evidence…" /></p>
  if (query.error) return <div className="public-topic-evidence">
    <p><FieldValue status="error" reason="Evidence could not be loaded for this country and scope." /></p>
    <button type="button" className="app-panel-button" onClick={() => void query.refetch()}>Retry evidence</button>
    {pack && 'status' in query.error && query.error.status === 404 && <Link className="app-text-link" to={{ search: currentNetworkSearch(params) }}>View current network</Link>}
  </div>
  const presentation = selected ? sectionPresentation(selected, country) : undefined
  const title = selected && (presentation?.title ?? sectionTitle(selected.section_id, country) ?? 'Selected evidence')
  const suppressed = selected?.suppressed || selected?.stats.omit === true
  const chart = presentation?.chartData
  const showChart = selected && chart && Object.keys(chart).length > 0 &&
    (chart.type !== 'gauge' || selected.section_id !== 'j2_bcr' || bcrEvidence(selected).central.state === 'value')
  return <section className="public-topic-evidence" aria-label="Selected exhibit evidence">
    <p className="public-evidence-scope">{scopeText}</p>
    <PackVerification />
    {selected && presentation ? <>
      <div className="public-topic-main">
        {!suppressed && selected.section_id === 'f1_gini' && <PublicExhibitDetails section={selected} country={country} />}
        <div className="public-topic-chart">
          <h2>{title}</h2>
          {suppressed ? <p><EvidenceValue field={missingEvidence(evidenceReason(selected.stats) ?? evidenceReason(selected.chart_data) ?? 'This exhibit is unavailable for the selected scope.')} /></p>
            : selected.section_id === 'a7_investment_gap' ? <AccessSupportingEvidence section={selected} />
              : selected.section_id === 'ps5_scenario_comparison' ? <ScenarioComparison section={selected} country={country} sources={sections} /> : <>
                {selected.section_id !== 'f1_gini' && <PublicExhibitDetails section={selected} country={country} />}
                {showChart && <ChartRenderer chartData={chart} />}
                {selected.section_id === 'f1_gini' && !showChart && <p><EvidenceValue field={missingEvidence('The selected pack does not supply distribution observations.')} /></p>}
              </>}
        </div>
      </div>
      {!suppressed && (presentation.interpretation || selected.narrative) && <div className="public-topic-interpretation"><Markdown content={presentation.interpretation ?? formatPearsonNarrative(selected.narrative, selected.stats, country)} /></div>}
    </> : <p><EvidenceValue field={missingEvidence(requested
      ? 'The selected exhibit is unavailable for this scope.' : 'No observations are available for this topic and scope.')} /></p>}
    {sections.length > 0 && <nav className="public-topic-exhibits" aria-label="Explore this evidence"><h2>Explore this evidence</h2>{sections.map(section => {
      const next = new URLSearchParams(params)
      next.set('country', country)
      next.set('exhibit', section.section_id)
      return <Link key={section.section_id} to={{ search: `?${next}` }} aria-current={selected?.section_id === section.section_id ? 'page' : undefined}>
        {sectionTitle(section.section_id, country) ?? section.section_id.replaceAll('_', ' ')}
      </Link>
    })}</nav>}
    <p>Ranks stay within the selected country.</p>
  </section>
}
