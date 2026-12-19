import { X, BookOpen } from "lucide-react"
import { Link, useSearchParams } from "react-router"
import { useEffect, useRef } from 'react'
import { useFilters, useProvenance } from "@/api/hooks"
import {CONCENTRATION_DEFINITION, PALMA_DEFINITION} from '@/lib/metricsCanon'
import {GITHUB_URL} from '@/lib/site'
import {AREA_TYPES,COUNTRIES,DIMENSION_API_IDS,regionsForCountry} from '@/lib/constants'
import { EVIDENCE_VIEWS } from '@/lib/evidenceViews'
import { evidenceField } from '@/components/evidence/evidenceFields'
import { fieldRecord, isFieldEnvelope } from '@/components/fieldState/fieldState'
import { EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { PackVerification } from '@/components/briefing/PackVerification'

function ProvenanceInputs({ inputs }: { inputs: Record<string, unknown> }) {
  const keys = new Set([...Object.keys(inputs), ...Object.keys(fieldRecord(inputs.unavailable))])
  keys.delete('unavailable')
  return <dl className="space-y-1">{[...keys].map(key => {
    const value = inputs[key]
    const nested = fieldRecord(value)
    return <div key={key} className="provenance-input text-[11px] font-mono">
      <dt className="text-muted-foreground">{key}</dt>
      <dd className="break-words">
        {Object.keys(nested).length > 0 && !isFieldEnvelope(value) ? <ProvenanceInputs inputs={nested} />
          : Array.isArray(value) ? <ol>{value.map((entry, index) => <li key={index}><ProvenanceInputs inputs={{ [String(index + 1)]: entry }} /></li>)}</ol>
            : <EvidenceValue field={evidenceField(undefined, key, inputs, 'The provenance record does not supply this input.')} />}
      </dd>
    </div>
  })}</dl>
}

interface Props {
  metricId: string
  onClose: () => void
}

export function ProvenancePanel({ metricId, onClose }: Props) {
  const { country, pack, region, urbanRural, mode } = useFilters()
  const [params] = useSearchParams()
  const equityMetrics = ['gini_national', 'palma_ratio', 'concentration_index']
  const exhibit = equityMetrics.includes(metricId) ? 'f1_gini' : params.get('exhibit') ?? params.get('view')
  const topic = Object.entries(DIMENSION_API_IDS).find(([, dimension]) =>
    exhibit && EVIDENCE_VIEWS[dimension]?.some(view => view.sections.includes(exhibit)),
  )?.[0]
  const scopedSearch = new URLSearchParams({ country, region, urban_rural: urbanRural, mode })
  if (pack) scopedSearch.set('pack', pack)
  if (exhibit) scopedSearch.set('exhibit', exhibit)
  const { data, isLoading, error, refetch } = useProvenance(metricId, country, pack)
  const inputs = data?.input_values ?? data?.inputs ?? {}
  const meaning = metricId === 'gini_national' ? 'Gini describes inequality in the distribution of scheduled trips per capita. Zero indicates equality; higher values indicate greater inequality. This is an in-country service measure.' : metricId === 'palma_ratio' ? PALMA_DEFINITION : metricId === 'concentration_index' ? CONCENTRATION_DEFINITION : null
  const panel = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const previous = document.activeElement
    const overflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    panel.current?.querySelector<HTMLButtonElement>('button')?.focus()
    const keydown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { event.preventDefault(); onClose(); return }
      if (event.key !== 'Tab') return
      const controls = panel.current?.querySelectorAll<HTMLElement>('button:not([disabled]),a[href],input:not([disabled]),select:not([disabled]),[tabindex="0"]')
      if (!controls?.length) return
      const first = controls[0], last = controls[controls.length - 1]
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus() }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus() }
    }
    document.addEventListener('keydown', keydown)
    return () => {
      document.removeEventListener('keydown', keydown)
      document.body.style.overflow = overflow
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus()
    }
  }, [onClose])

  return (
    <>
      {/* Backdrop */}
      <div className="fixed inset-0 bg-stone-900/10 z-40" onClick={onClose} aria-hidden="true" />

      {/* Panel */}
      <div ref={panel} role='dialog' aria-modal='true' aria-label='Data provenance' className="provenance-panel fixed top-0 right-0 h-full w-[min(100%,360px)] app-glass-strong border-l border-white/50 shadow-2xl z-50 flex flex-col">
        <div className="flex items-center justify-between px-4 py-3.5 border-b border-border/60">
          <div className="flex items-center gap-2">
            <BookOpen className="w-4 h-4 text-primary" />
            <h3 id='provenance-title' className="text-sm font-semibold text-foreground">Evidence & calculation</h3>
          </div>
          <button onClick={onClose} className="text-muted-foreground hover:text-foreground transition-colors" aria-label="Close provenance panel">
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-4">
          <p className='text-xs text-muted-foreground mb-3'>{country.charAt(0).toUpperCase() + country.slice(1)} · {pack || 'current network'} · national metric provenance. Regional exhibits may use a different denominator.</p>
          <p className="text-[11px] font-mono text-primary/70 uppercase tracking-wide mb-4">{metricId}</p>

          <PackVerification scope={`${country} · ${pack || 'Current registered network'} · national scope`} />
          {topic && <Link className="app-text-link" to={{ pathname: `/briefings/${topic}`, search: `?${scopedSearch}` }}>
            Open the scoped exhibit and its sources
          </Link>}
          {isLoading && <p><FieldValue status="loading" reason="Loading evidence provenance…" /></p>}
          {error && <div className="text-xs text-muted-foreground">
            <p><FieldValue status="error" reason="Provenance is unavailable for this metric, country and network date." /></p>
            <button type="button" className="app-panel-button mt-3" onClick={() => void refetch()}>Retry provenance</button>
          </div>}

          {data && (
            <div className="space-y-4">
              <section><h4 className='text-xs font-semibold'>{metricId==='gini_national'?'Gini of trips per capita':'Stored metric value'}</h4><p className='text-3xl text-primary mt-2'><EvidenceValue field={evidenceField(undefined, 'value', data, 'The provenance record does not supply this metric value.')}
                digits={metricId === 'palma_ratio' ? 3 : 4} unit={metricId === 'palma_ratio' ? '×' : undefined} /></p>{meaning && <><h4 className='text-xs font-semibold mt-4'>What this measures</h4><p className='text-xs text-muted-foreground leading-relaxed mt-2'>{meaning}</p></>}</section>
              {data.description && (
                <section>
                  <p className="text-[11px] font-mono uppercase tracking-wide text-muted-foreground/60 mb-1">Description</p>
                  <p className="text-xs text-muted-foreground leading-relaxed">{data.description}</p>
                </section>
              )}

              {data.formula && (
                <section>
                  <p className="text-[11px] font-mono uppercase tracking-wide text-muted-foreground/60 mb-1">Formula</p>
                  <pre className="text-[11px] font-mono bg-muted rounded p-3 text-foreground overflow-x-auto whitespace-pre-wrap">
                    {data.formula}
                  </pre>
                </section>
              )}

              {data.notebook && (
                <section>
                  <p className="text-[11px] font-mono uppercase tracking-wide text-muted-foreground/60 mb-1">Notebook</p>
                  <p className="text-xs font-mono text-primary">{data.notebook}</p>
                </section>
              )}

              {data.source_files && data.source_files.length > 0 && (
                <section>
                  <p className="text-[11px] font-mono uppercase tracking-wide text-muted-foreground/60 mb-1">Source files</p>
                  <ul className="space-y-1">
                    {data.source_files.map((f) => (
                      <li key={f} className="text-[11px] font-mono text-muted-foreground">{f}</li>
                    ))}
                  </ul>
                </section>
              )}

              {Object.keys(inputs).length > 0 && (
                <section>
                  <p className="text-[11px] font-mono uppercase tracking-wide text-muted-foreground/60 mb-1">Input values</p>
                  <ProvenanceInputs inputs={inputs} />
                </section>
              )}
              <section className='provenance-scope'><h4>Scope and processing</h4><dl><div><dt>Country</dt><dd>{COUNTRIES.find(row=>row.code===country)?.name??country}</dd></div><div><dt>Network</dt><dd>{pack||'Current registered network'}</dd></div><div><dt>Requested region</dt><dd>{regionsForCountry(country).find(row=>row.code===region)?.name??region}</dd></div><div><dt>Requested area</dt><dd>{AREA_TYPES.find(row => row.code === urbanRural)?.name ?? urbanRural}</dd></div><div><dt>Requested network mode</dt><dd>{mode === 'all' ? 'All public transport' : 'Bus'}</dd></div><div><dt>Metric scope</dt><dd>Stored national provenance</dd></div></dl><p>A regional view does not refit or relabel this national provenance.</p></section>
              <section className='provenance-scope'><h4>Open source</h4><a className='app-text-link' href={GITHUB_URL} target='_blank' rel='noopener noreferrer'>Data sources and calculation code</a><h4 className='mt-4'>Limitations</h4><p>This metric describes the stored evidence. It does not establish causes.</p></section>
            </div>
          )}
        </div>
        <div className='p-4 border-t border-border'><button type='button' className='app-text-link' onClick={onClose}>Return to plot</button></div>
      </div>
    </>
  )
}
