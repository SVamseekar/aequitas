import { finiteObservation } from '@/lib/serviceData'
import { lazy, Suspense, useMemo } from "react"
import { useSearchParams } from 'react-router'
import { useFilters, useTimeSeries } from "@/api/hooks"
import { AREA_TYPES, COUNTRIES, regionsForCountry } from "@/lib/constants"
import { filterSentence } from "@/lib/scoreFormat"
import { isLondonRural } from "@/lib/uniqueExhibits"
import { BriefingActions } from '@/components/shared/BriefingActions'
import { downloadCsv } from '@/lib/downloadCsv'
import { coveragePresentation } from '@/lib/coverage'
import { EvidenceTable, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField } from '@/components/evidence/evidenceFields'
import { FieldValue } from '@/components/fieldState/FieldValue'
import type { TimePoint } from '@/api/types'
import { TIME_METRICS, timeMetric } from '@/components/briefing/timeMetrics'

const TimeLineChart = lazy(() => import("@/components/charts/TimeLineChart"))

export default function TimePage() {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const countryName = COUNTRIES.find((c) => c.code === country)?.name ?? country
  const regionName = regionsForCountry(country).find((r) => r.code === region)?.name ?? region
  const areaName = AREA_TYPES.find((a) => a.code === urbanRural)?.name ?? urbanRural
  const place = filterSentence(regionName, areaName)
  const packReady = COUNTRIES.find((c) => c.code === country)?.packReady ?? false
  const areaNoun =
    country === "ireland"
      ? "Small Areas"
      : country === "netherlands"
        ? "buurten"
        : country === "france"
          ? "IRIS"
          : "LSOAs"
  const [params, setParams] = useSearchParams()
  const { id: metric, label: metricLabel, unit, digits } = timeMetric(params, country)
  const setMetric = (value: string) => { const next = new URLSearchParams(params); next.set('metric', value); setParams(next) }
  const series = useTimeSeries(country, region, urbanRural, metric, pack)
  const londonRural = isLondonRural(region, urbanRural)

  const points = useMemo(() => series.data?.points ?? [], [series.data?.points])
  const deltaUnit = unit === '%' ? ' pp' : ' points'
  const exportObservations = () => downloadCsv('aequitas-network-observations.csv', ['country', 'region', 'area', 'metric', 'network_date', 'value', 'areas', 'current'], points.map(point => [country, region, urbanRural, metric, point.as_of, point.value, point.n_areas, point.current ? 'true' : 'false']))
  const latest = points.at(-1)
  const observation = (point?: TimePoint) => <EvidenceValue field={evidenceField(
    undefined, 'value', point, 'This network date does not supply this metric.',
  )} unit={unit.trim()} digits={digits} />
  const compare = useMemo(() => {
    const numbered = points.filter((p) => finiteObservation(p.value))
    if (numbered.length < 2) return null
    const a = numbered[0]
    const b = numbered[numbered.length - 1]
    return {
      from: a.as_of,
      to: b.as_of,
      delta: Number(((b.value as number) - (a.value as number)).toFixed(2)),
    }
  }, [points])

  if (!packReady) {
    return (
      <div data-testid="time-page">
        <h1 className="text-2xl font-semibold mb-2">Time</h1>
        <p className="text-sm text-muted-foreground max-w-xl">
          <EvidenceValue field={evidenceField(undefined, 'value', {}, `No network pack is registered for ${countryName}.`)} />
        </p>
      </div>
    )
  }

  if (londonRural) {
    return (
      <div data-testid="time-page">
        <h1 className="text-2xl font-semibold mb-2">Time — {place}</h1>
        <p className="text-sm text-muted-foreground max-w-xl">
          London has no rural LSOAs under the official classification — this filter is empty.
        </p>
      </div>
    )
  }

  return (
    <div data-testid="time-page" className='time-page'>
      <div className='time-heading'><div>
      <h1 className="text-2xl sm:text-3xl font-semibold tracking-tight mb-1">
        Time — {metricLabel}
      </h1>
      <p className="text-sm text-muted-foreground mb-4 max-w-2xl">
        {countryName} · {place === countryName ? '' : `${place} · `}{areaNoun} · registered network dates{pack && ` · Selected pack ${pack}`}.{mode === 'all' && ' The history endpoint does not apply network mode filters.'}
      </p>
      </div><div className='flex gap-2'><BriefingActions /><button type='button' className='app-panel-button' disabled={!points.length || Boolean(series.error)} onClick={exportObservations}>Export observations CSV</button></div></div>

      <div className="time-metric-tabs" role='group' aria-label='Time metric'>
        {TIME_METRICS.map((m) => (
          <button
            key={m.id}
            type="button"
            onClick={() => setMetric(m.id)}
            aria-pressed={metric === m.id}
            className={`px-3 py-1.5 text-sm rounded-xl border ${
              metric === m.id
                ? "border-primary bg-primary/10 text-foreground"
                : "border-white/50 text-muted-foreground"
            }`}
          >
            {m.id === 'pct_400m' ? coveragePresentation(country).shortLabel : m.label}
          </button>
        ))}
      </div>

      {series.isLoading ? (
        <p><FieldValue status="loading" reason="Loading network observations…" /></p>
      ) : (series.error as { status?: number } | null)?.status === 404 ||
        String(series.error?.message ?? "").includes("API 404") ? (
        <p className="text-sm text-muted-foreground max-w-xl" data-testid="unknown-pack">
          <EvidenceValue field={evidenceField(undefined, 'value', {}, `Unknown pack ${pack || 'date'} for ${countryName}.`)} />
        </p>
      ) : series.error ? <div className="app-panel"><p><FieldValue status="error" reason="Network observations could not be loaded." /></p>
          <button type="button" className="app-panel-button" onClick={() => void series.refetch()}>Retry network observations</button></div> : series.data?.empty ? (
        <p><EvidenceValue field={evidenceField(undefined, 'value', { reason: series.data.empty_reason }, 'No dated observations are stored for this scope.')} /></p>
      ) : (
        <>
          {series.data?.one_date ? (
            <p className="text-sm text-foreground mb-3" data-testid="one-date-note">
              Only one network date in this checkout.
            </p>
          ) : null}
          <p className="text-sm text-muted-foreground mb-3">{series.data?.note}</p>
          <div className='app-time-grid'>
          <section className='app-panel'>
          <h2>{metricLabel} over time</h2>
          <Suspense fallback={<p><FieldValue status="loading" reason="Loading time chart…" /></p>}>
            <TimeLineChart
              points={points}
              metricLabel={metricLabel}
              areaNoun={areaNoun}
            />
          </Suspense>
          <p className='mt-2'>{points.length === 2 ? 'Two observations; no trend conclusion.' : 'Registered observations only; no forecast.'}</p>
          </section>
          <aside className='app-panel'>
            <h2>Latest value</h2><p>{latest?.as_of ?? 'No dated observation'}</p>
            <p className={finiteObservation(latest?.value) ? 'app-score-number [&_[data-field-state=value]>span]:[font:inherit]! [&_[data-field-state=value]>span]:[color:inherit]!' : 'text-sm'}>{observation(latest)}</p>
          {compare ? (
            <p className="text-sm mt-4" data-testid="time-delta">
              Change from {compare.from} to {compare.to} · {compare.delta > 0 ? "+" : ""}
              {compare.delta.toFixed(1)}{deltaUnit}.
            </p>
          ) : null}
          <p className='mt-5'>{metric === 'pct_400m' ? coveragePresentation(country).definition : metric === 'evening_isolated_pct' ? 'Share of areas with no service after 19:00 on a typical weekday.' : metric === 'mean_sqi' ? 'Mean scheduled service quality index.' : 'Composite in-country score; missing components are dropped and weights renormalised.'}</p>
          </aside></div>
          <section className="app-panel mt-4">
          <h2>Registered observations</h2>
          <EvidenceTable name="Registered observations" columns={['Network date', metricLabel, areaNoun]}>
            {points.map(point => <tr key={point.pack_id}>
              <th scope="row"><time dateTime={point.as_of}>{point.as_of}</time>{point.current ? ' (current)' : ''}</th>
              <td>{observation(point)}</td>
              <td><EvidenceValue field={evidenceField(undefined, 'n_areas', point, 'This network date does not supply the area count.')} /></td>
            </tr>)}
          </EvidenceTable>
          </section>
        </>
      )}
    </div>
  )
}
