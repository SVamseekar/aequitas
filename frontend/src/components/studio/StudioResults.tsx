import { useState } from 'react'
import { ChartDataDisclosure } from '@/components/charts/DataTable'
import { EvidenceDetails, EvidenceTable, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField, missingEvidence } from '@/components/evidence/evidenceFields'
import { fieldNumber } from '@/components/fieldState/fieldState'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { hasStudioImpact, type StudioPatch, type StudioResult } from '@/lib/studio'
import StudioResultMap from './StudioResultMap'
import StudioGainsChart, { type DecileRow } from './StudioGainsChart'

interface Props { result: StudioResult | null; patch: StudioPatch; gains?: boolean; loading?: boolean; error?: string | null }
export default function StudioResults({ result, patch, gains = false, loading = false, error }: Props) {
  const [mode, setMode] = useState<'baseline' | 'after' | 'difference'>('difference')
  const computed = hasStudioImpact(result)
  const ranks: Record<string, string> = { england: 'IMD', ireland: 'HP', netherlands: 'SES-WOA', france: 'F-EDI' }
  const rank = ranks[patch.country] ?? 'In-country deprivation'
  const unavailable = result?.note || 'A completed impact calculation is required.'
  const rows: DecileRow[] = Array.from({ length: 10 }, (_, i) => {
    const decile = i + 1
    const observed = computed && result?.areas.some(area => area.imd_decile === decile)
    const row = result?.deciles.find(item => item.imd_decile === decile)
    // The job omits unchanged deciles from the summary array. Area rows establish which deciles were observed.
    return { decile, gained: observed ? (row ? row.people_gained : 0) : null, lost: observed ? (row ? row.people_lost : 0) : null }
  })
  const count = (value: number | null) => evidenceField(undefined, 'value', { value },
    computed ? 'The run does not supply this decile observation.' : unavailable)
  const metric = (key: keyof StudioResult, reason = 'The run does not supply this result.') => computed
    ? evidenceField(undefined, key, result ? { ...result } : undefined, reason) : missingEvidence(unavailable)
  const change = computed && fieldNumber(result?.score_before) && fieldNumber(result.score_after)
    ? result.score_after - result.score_before : null
  if (loading) return <p className="studio-notice"><FieldValue status="loading" reason="Waiting for the calculation result…" /></p>
  if (error && !result) return <p className="studio-notice"><FieldValue status="error" reason={error} /></p>
  return <div data-testid='studio-result'>
    {!computed ? <p className='studio-notice mb-4'>{result ? result.note : 'Result layout preview · actual figures appear after a completed run.'} No computed impact is displayed.</p> : <p className='studio-notice mb-4'>{result?.note} Stop coverage results use the walk-to-stop calculation.</p>}
    {gains ? <>
      <div className='studio-two-columns'>
        <section className='app-panel'><h2>Change in access by {rank} decile</h2><p>People within 400 m of a stop · in-country ranks</p><StudioGainsChart rows={rows} /></section>
        <section className='app-panel'><h2>Who gains and loses</h2>{computed && result ? <StudioResultMap result={result} mode='difference' ops={result.patch.ops} /> : <div className='studio-empty studio-chart-empty'>The area map appears after calculation.<br />No computed spatial change yet.</div>}<p>Area centroids show gains and losses. They do not represent travel time or a continuous accessibility surface.</p></section>
      </div>
      <section className="app-panel mt-4"><h2>{rank} decile results</h2>
        <EvidenceTable name="Decile results" columns={[`${rank} decile`, 'People gained', 'People lost', 'Cell definition']}>
          {rows.map(row => <tr key={row.decile}><th scope="row">{row.decile}</th>
            <td><EvidenceValue field={count(row.gained)} /></td><td><EvidenceValue field={count(row.lost)} /></td>
            <td>Population in decile {row.decile} within the selected area</td></tr>)}
        </EvidenceTable>
        <p>Zero means observed areas had no change.</p>
      </section>
    </> : <>
      <div className='studio-map-tabs' role='group' aria-label='Result map mode'>{(['baseline', 'after', 'difference'] as const).map(item => <button type='button' key={item} aria-pressed={item === mode} onClick={() => setMode(item)}>{item.charAt(0).toUpperCase() + item.slice(1)}</button>)}</div>
      <div className='studio-results-layout'>
        <section className='app-panel'>{computed && result ? <StudioResultMap result={result} mode={mode} ops={result.patch.ops} /> : <div className='studio-empty studio-map-empty'>No completed impact calculation.<br />{mode.charAt(0).toUpperCase() + mode.slice(1)} coverage will appear here.</div>}</section>
        <aside className='studio-result-aside'>
          <section className='app-panel'><h2>{mode === 'difference' ? 'Change in stop coverage' : `${mode === 'baseline' ? 'Baseline' : 'After'} stop coverage`}</h2><div className='studio-legend'>{mode === 'difference' ? <span><i className='loss' />People lost</span> : null}<span><i className='neutral' />{mode === 'difference' ? 'No change' : 'Outside 400 m'}</span><span><i className='gain' />{mode === 'difference' ? 'People gained' : 'Within 400 m'}</span></div><p>Population at area centroids</p></section>
          <section className="app-panel"><h2>Score comparison</h2><EvidenceDetails metrics={[
            { label: 'Score before', field: metric('score_before'), digits: 1, unit: '/ 100' },
            { label: 'Score after', field: metric('score_after'), digits: 1, unit: '/ 100' },
            { label: 'Change', field: evidenceField(undefined, 'change', { change }, computed ? 'Change requires both scores.' : unavailable), digits: 1 },
          ]} /></section>
          <section className="app-panel"><h2>People affected</h2><EvidenceDetails metrics={[
            { label: 'Gained access', field: metric('people_gained') },
            { label: 'Lost access', field: metric('people_lost') },
            { label: 'Areas analysed', field: metric('n_areas') },
          ]} /></section>
        </aside>
      </div>
    </>}
    {computed && result && <section className="app-panel mt-4" aria-label="Stop coverage by area">
      <ChartDataDisclosure chartData={{
        title: 'Studio stop coverage by area',
        columns: ['area', 'baseline_coverage', 'after_coverage', 'change_in_people_covered'],
        data: result.areas.map(area => ({
          area: area.name || area.area,
          baseline_coverage: area.covered_before,
          after_coverage: area.covered_after,
          change_in_people_covered: area.delta_people,
        })),
        unavailable: { change_in_people_covered: 'The run does not supply a population change for this area.' },
      }} />
    </section>}
    {computed && result?.narrative ? <p className='mt-4'>{result.narrative}</p> : null}
    {result?.default_region_note ? <p className='studio-notice mt-4'>{result.default_region_note}</p> : null}
  </div>
}
