import { useQuery } from '@tanstack/react-query'
import { useFilters, useOps, usePackDates } from '@/api/hooks'
import type { FieldState } from '@/api/types'
import { EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField, missingEvidence } from '@/components/evidence/evidenceFields'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { COUNTRIES } from '@/lib/constants'
import type { TickerChip } from '@/lib/tickerCountry'

export function MetricsTicker() {
  const { country, region, urbanRural, pack, mode } = useFilters()
  const ops = useOps(country, pack)
  const packs = usePackDates()
  const dates = packs.data?.[country]?.dates
  const historical = Boolean(pack && !['current', 'latest'].includes(pack.toLowerCase()))
  const published = dates?.find(row => row.pack_id === pack || row.as_of === pack)
  const ticker = useQuery({
    queryKey: ['metrics', 'ticker', country, region, urbanRural, pack, mode],
    queryFn: async () => {
      const params = new URLSearchParams({ region, urban_rural: urbanRural, country })
      if (pack) params.set('pack', pack)
      params.set('mode', mode)
      const response = await fetch(`/api/metrics/ticker?${params}`)
      if (response.status === 404 && historical) return { kind: 'unknown' } as const
      if (!response.ok) throw new Error(`Ticker request failed (${response.status})`)
      return { kind: 'observations', rows: await response.json() as TickerChip[] } as const
    },
    staleTime: 30_000,
  })
  const date = published?.as_of
  const countryName = COUNTRIES.find(item => item.code === country)?.name ?? country
  const opsData = ops.data
  const opsField: FieldState = !opsData || opsData.empty
    ? missingEvidence(opsData?.empty_reason ?? 'No collector observations are stored.')
    : evidenceField(undefined, 'pct_late', opsData, opsData.n_with_delay === 0 ? 'No updates carried a delay field.' : 'No late share is stored.')
  const rows = ticker.data?.kind === 'observations' && Array.isArray(ticker.data.rows) ? ticker.data.rows : []
  return <section aria-label="Scoped headline metrics" className="border-b border-white/50 bg-white/20 backdrop-blur-2xl">
    <div className="flex items-center min-h-9 overflow-x-auto focus-visible:outline-2 focus-visible:outline-ring" tabIndex={0} aria-label="Scroll headline metrics">
      {ticker.isPending ? <FieldValue status="loading" reason="Loading headline metrics…" />
        : ticker.isError ? <FieldValue status="error" reason="Headline metrics could not be loaded." />
          : ticker.data?.kind === 'unknown' ? <Metric label={countryName} field={missingEvidence(`Unknown network date ${pack}.`)} />
            : <>
              {historical && <Metric label={date ? 'Network date' : 'Selected pack'} field={{ state: 'value', value: date ?? pack }} />}
              {rows.filter(row => !historical || row.key !== 'network_date').map(row => <Metric key={row.key} label={row.label}
                field={evidenceField(undefined, 'value', row, 'The selected scope does not supply this ticker value.')} note={row.sub} />)}
              {!rows.length && <Metric label={countryName} field={missingEvidence('No ticker figures are stored for this scope.')} />}
              {opsData && <Metric label="Ops late share" field={opsField} unit="%" digits={0}
                note={opsData.empty ? undefined : 'Latest collector snapshot'} />}
              {opsData && !opsData.empty && opsData.pct_late == null && <Metric label="Ops updates" field={evidenceField(undefined, 'n_updates', opsData)} />}
            </>}
    </div>
  </section>
}

function Metric({ label, field, note, unit, digits }: { label: string; field: FieldState; note?: string; unit?: string; digits?: number }) {
  return <div className="flex items-center gap-3 px-5 shrink-0 text-xs">
    <span className="text-muted-foreground">{label}</span>
    <strong className="tabular-nums text-primary"><EvidenceValue field={field} unit={unit} digits={digits} /></strong>
    {note && <span className="text-muted-foreground">{note}</span>}
  </div>
}
