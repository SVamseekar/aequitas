import { Link, useSearchParams } from 'react-router'
import { useFilters, useSections } from '@/api/hooks'
import type { SectionItem } from '@/api/types'
import { ChartRenderer } from '@/components/charts/ChartRenderer'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { evidenceReason, fieldText, readField } from '@/components/fieldState/fieldState'
import { COUNTRY_BRIEFS } from '@/lib/briefingCatalog'
import { sectionFields, sectionPresentation } from '@/lib/sectionPresentation'
import { sectionTitle, statLabel } from '@/lib/constants'
import { canonicalExhibitId, evidenceSearch, requestedExhibitId } from '@/lib/uniqueExhibits'
import { EVIDENCE_VIEWS } from '@/lib/evidenceViews'
import { SectionCard } from './SectionCard'
import { ChartInsights } from './ChartInsights'
import { CorrelationModel } from './CorrelationModel'

const dimension = 'correlations'
const matrixId = 'd7_deprivation_urban_rural'
const indexLabels: Record<string, string> = { ireland: 'HP', netherlands: 'SES-WOA', france: 'F-EDI' }
const originNotes: Record<string, string> = {
  ireland: 'This exhibit uses the Small Area ethnicity records in the selected Irish pack.',
  netherlands: 'CBS herkomst buiten Europa describes origin.',
  france: 'INSEE immigrés share describes origin.',
}

export function CountryCorrelations({ sections }: { sections: SectionItem[] }) {
  const { country, region, urbanRural, pack, mode, setMode } = useFilters()
  const [params, setParams] = useSearchParams()
  const originQuery = useSections('equity', region, urbanRural, country, pack, mode)
  const origin = originQuery.data?.sections.find(section => section.section_id === 'f3_ethnic_access')
  const heatmap = sections.find(section => section.section_id === matrixId)
  const extras = sections.filter(section => section !== heatmap)
  const brief = COUNTRY_BRIEFS.find(item => item.code === country)
  const index = indexLabels[country] ?? 'Deprivation'
  const originLabel = country === 'ireland' ? 'Ethnicity' : 'Origin share'
  const view = params.get('view')
  const requested = requestedExhibitId(dimension, params) ?? canonicalExhibitId(dimension, params.get('exhibit') ?? view)
  const group = EVIDENCE_VIEWS.correlations.find(item => item.id === view)
  const grouped = group && group.sections.length > 1 ? extras.find(section => group.sections.includes(section.section_id)) : undefined
  const extra = extras.find(section => section.section_id === requested) ?? (requested === view ? grouped : undefined)
  const current = ['origin', 'sources'].includes(view ?? '') ? view
    : requested && requested !== matrixId ? 'more' : 'matrix'
  const target = (viewId: string) => ({ search: `?${evidenceSearch(params, viewId)}` })
  const title = (section: SectionItem) => sectionPresentation(section, country).title
    ?? fieldText(section.stats.title) ?? fieldText(section.chart_data.title) ?? sectionTitle(section.section_id, country)
    ?? section.section_id.replaceAll('_', ' ')
  const facts = heatmap ? sectionFields(heatmap).filter(({ name }) =>
    ['n_with_ses', 'n_without_ses', 'n_with_fedi', 'n_without_fedi'].includes(name)) : []
  const heatmapChart = heatmap && sectionPresentation(heatmap, country).chartData
  const hasHeatmap = heatmapChart && (heatmapChart.type || heatmapChart.empty_reason)
  const sourceFacts = [['Transport', brief?.network], ['Population and geography', brief?.geography], ['Deprivation', brief?.deprivation], ['Network date', pack || 'Current registered network']]

  return <div className="country-correlations">
    <nav className="evidence-tabs" aria-label="Country correlation views">
      {[
        ['matrix', `${index} × urban/rural`, matrixId],
        ['origin', originLabel, 'origin'],
        ['sources', 'Notes & sources', 'sources'],
        ['more', 'More evidence', extra?.section_id ?? extras[0]?.section_id ?? 'more'],
      ].map(([id, label, destination]) => <Link key={id} to={target(destination)} aria-current={current === id ? 'page' : undefined}>{label}</Link>)}
    </nav>

    {current === 'origin' && <>
      <section className="app-panel mb-4"><h2>{originLabel} and access</h2><p>{originNotes[country]} Associations at area level do not establish causation.</p></section>
      {originQuery.isPending ? <p><FieldValue status="loading" reason="Loading origin evidence…" /></p>
        : originQuery.error ? <div><p><FieldValue status="error" reason="Origin evidence could not be loaded." /></p><button className="app-panel-button" type="button" onClick={() => void originQuery.refetch()}>Retry origin evidence</button></div>
        : origin ? <SectionCard section={origin} featured />
        : <p className="app-panel"><FieldValue state={{ kind: 'null', reason: 'No origin or ethnicity observations are stored for this selected country and pack.' }} /></p>}
    </>}

    {current === 'sources' && <section className="app-panel">
      <h2>Notes and sources · {brief?.name}</h2>
      <dl className="country-source-facts">{sourceFacts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd><FieldValue state={readField({ value }, 'value')} /></dd></div>)}</dl>
      <p>Coverage is the share of population within 400 m of a stop. Geography and deprivation vintages stay separate from network dates. Deciles stay within {brief?.name}.</p>
      {country === 'france' && <p>Coverage is limited to metropolitan France.</p>}
    </section>}

    {current === 'more' && <>
      {extras.length > 0 && <label className="country-exhibit-control">Additional warehouse exhibit
        <select value={extra?.section_id ?? ''} onChange={event => setParams(evidenceSearch(params, event.target.value))}>
          {!extra && <option value="" disabled>Select an exhibit</option>}
          {extras.map(section => <option key={section.section_id} value={section.section_id}>{title(section)}</option>)}
        </select>
      </label>}
      {extra && !extra.stats.omit && (
        ['g3_coverage_model', 'g4_shap', 'd8_feature_importance'].includes(extra.section_id)
        && (extra.stats.model_scope || extra.stats.fit_method)
      )
        ? <CorrelationModel key={extra.section_id} section={extra} country={country} />
        : extra ? <SectionCard key={extra.section_id} section={extra} featured />
        : <p className="app-panel"><FieldValue state={{ kind: 'null', reason: 'This correlation exhibit is unavailable for the selected country and filter.' }} /></p>}
    </>}

    {current === 'matrix' && <>
      <div className="country-correlation-layout">
        <section className="app-panel">
          <h2>Population coverage within 400 m of stops</h2>
          <p>Share of population by {index} decile and the stored urban/rural grouping.</p>
          {hasHeatmap && !heatmap?.stats.omit ? <ChartRenderer chartData={heatmapChart} />
            : <p><FieldValue state={{ kind: 'null', reason: (heatmap && evidenceReason(heatmap.stats)) ?? 'No coverage cells are stored for this filter.' }} /></p>}
        </section>
        <aside>
          {country === 'netherlands' && <section className="app-panel"><h2>Service type</h2><div className="country-mode-controls">
            {[['bus', 'Bus'], ['all', 'All public transport']].map(([value, label]) => <button type="button" key={value} aria-pressed={mode === value} onClick={() => setMode(value)}>{label}</button>)}
          </div></section>}
          <section className="app-panel">
            {heatmap && <ChartInsights section={heatmap} country={country} showFieldStates={false} />}
            <details className="country-view-scope"><summary>View scope</summary><dl className="country-source-facts">
              <div><dt>Coverage measure</dt><dd>400 m population coverage</dd></div>
              <div><dt>Geography</dt><dd>Stored urban/rural grouping</dd></div>
              <div><dt>Index</dt><dd><FieldValue state={readField({ value: brief?.deprivation }, 'value')} /></dd></div>
            </dl></details>
          </section>
          {facts.length > 0 && <section className="app-panel"><h2>Index observations</h2><dl className="country-source-facts">
            {facts.map(({ key, name, state }) => <div key={key}><dt>{statLabel(name, country)}</dt><dd><FieldValue state={state} /></dd></div>)}
          </dl></section>}
          {country === 'ireland' && <section className="app-panel"><h2>{originLabel} evidence</h2>
            <p>{originQuery.isPending ? <FieldValue status="loading" reason="Checking this pack…" />
              : originQuery.error ? <FieldValue status="error" reason="Could not check this pack." />
              : origin && !origin.stats.omit ? 'Stored observations available in this pack.'
              : <FieldValue state={{ kind: 'null', reason: 'No observations are stored in this pack.' }} />}</p>
            <Link className="app-text-link" to={target('origin')}>Open {originLabel.toLowerCase()}</Link>
          </section>}
        </aside>
      </div>
      <div className="country-correlation-notes">
        <section className="app-panel"><h2>About this view</h2><p>{index} deciles describe deprivation within {brief?.name}.</p></section>
        <section className="app-panel"><h2>Data sources</h2><p>{brief?.network} · {brief?.geography} · {brief?.deprivation}</p></section>
      </div>
    </>}
  </div>
}
