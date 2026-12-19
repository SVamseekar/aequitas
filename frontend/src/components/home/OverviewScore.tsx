import { Link, useSearchParams } from 'react-router'
import { useFilters, useScore } from '@/api/hooks'
import type { ScoreComponent } from '@/api/types'
import { EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField, evidenceHasValue, missingEvidence } from '@/components/evidence/evidenceFields'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { coveragePresentation } from '@/lib/coverage'

const componentField = (component: ScoreComponent) => evidenceField(undefined, 'value', component,
  'This score component was excluded because the selected scope supplied no value.')
const weight = (component: ScoreComponent) => <EvidenceValue field={evidenceField(undefined, 'weight_used', component)} divisor={0.01} digits={0} unit="%" />

const labels: Record<string, string> = { pop_within_400m: 'Coverage (400 m)', evening_served: 'Evening service', weekday_frequency: 'Weekday service quality', deprivation_service: 'Service equity' }

export function OverviewScore({ fallbackScore, expanded = false,details=false }: { fallbackScore: number | null; expanded?: boolean;details?:boolean }) {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const score = useScore(region, urbanRural, country, pack, mode)
  const summary = evidenceField(undefined, 'score', score.data ?? { score: fallbackScore },
    score.data?.note ?? 'The selected scope does not supply a score.')
  const componentLabel = (id: string, fallback: string) => id === 'pop_within_400m' ? coveragePresentation(country).shortLabel : labels[id] ?? fallback
  const [params] = useSearchParams()
  const next = new URLSearchParams(params)
  next.set('view', expanded ? 'map' : 'score')
  if(details)return <section className='app-panel overview-component-details'><h2>Component details</h2>
    {score.isLoading?<p><FieldValue status="loading" reason="Loading score components…" /></p>:score.isError?<p><FieldValue status="error" reason="Component details unavailable for this selection." /></p>:score.data?<dl>{score.data.components.map(component=><div key={component.id}><dt>{componentLabel(component.id,component.label)}</dt><dd><EvidenceValue field={componentField(component)} divisor={0.01} digits={2} unit="/ 100" /><p>{weight(component)} weight used</p></dd></div>)}</dl>:<p><EvidenceValue field={missingEvidence('No component details are stored for this scope.')} /></p>}
    <p>Missing inputs are dropped and remaining weights renormalised. Service equity is separate from Gini.</p>
  </section>
  if (expanded) return (
    <section className='app-panel'>
      <h2>How the in-country score is calculated</h2>
      <p>Weighted sum of four components. Missing components are dropped and the remaining weights are renormalised.</p>
      {score.isLoading && <p><FieldValue status="loading" reason="Loading score components…" /></p>}
      {score.isError && <p><FieldValue status="error" reason="Score components could not be loaded." /></p>}
      {score.data && <>
        <p className='mt-5 bg-muted p-4'>{score.data.formula}</p>
        <div className='overflow-x-auto mt-5'><table className='w-full text-sm text-left border-collapse'>
          <caption className='sr-only'>Score components and their actual weights for the selected filter</caption>
          <thead><tr className='border-b border-border'><th className='p-3'>Component</th><th className='p-3'>Weight used</th><th className='p-3'>Value / 100</th><th className='p-3'>Contribution</th></tr></thead>
          <tbody>{score.data.components.map(c => <tr key={c.id} className='border-b border-border'><th className='p-3 font-normal'>{componentLabel(c.id, c.label)}</th><td className='p-3'>{weight(c)}</td><td className='p-3'><EvidenceValue field={componentField(c)} divisor={0.01} digits={2} /></td><td className='p-3'><EvidenceValue field={evidenceField(undefined, 'contribution', {
            contribution: c.value == null || c.weight_used == null ? null : c.value * c.weight_used * 100,
          }, 'Contribution requires both a component value and its used weight.')} digits={2} /></td></tr>)}</tbody>
        </table></div>
        <p className='mt-4'>Service equity is one minus the absolute deprivation–service correlation. It is distinct from the Gini coefficient.</p>
        <p className='mt-3'>{coveragePresentation(country).definition}{country === 'england' ? ' The legacy formula identifier pop_within_400m_share retains this area-based input; the calculation is unchanged.' : ''}</p>
        {score.data.note && <p className='mt-3'>{score.data.note}</p>}
      </>}
      <Link to={{ search: `?${next}` }} className='app-text-link inline-block mt-5'>Return to map</Link>
    </section>
  )
  return (
    <section className='app-panel overview-score-summary'>
      <h3><Link to={{ search: `?${next}` }} aria-label='How the score works'>In-country score</Link></h3>
      <p className="app-score-number break-words [&_[data-field-state=value]>span]:[font:inherit]! [&_[data-field-state=value]>span]:[color:inherit]! [&_[data-field-state=null]_span]:text-sm! [&_[role=status]]:text-sm! [&_[role=alert]]:text-sm!">{score.isLoading && fallbackScore == null ? <FieldValue status="loading" reason="Loading in-country score…" />
        : score.isError && fallbackScore == null ? <FieldValue status="error" reason="In-country score could not be loaded." />
          : <><EvidenceValue field={summary} digits={1} />{evidenceHasValue(summary) && <span> / 100</span>}</>}</p>
      <p>Coverage, evening service, weekday quality and service equity.</p>
      {score.isLoading && <p role='status' className='mt-3'>Loading components…</p>}
      {score.isError && <p className='mt-3'>Component details unavailable.</p>}
    </section>
  )
}
