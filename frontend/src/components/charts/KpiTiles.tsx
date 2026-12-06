import HorizontalBarChart from './HorizontalBarChart'
import { ChartDataDisclosure } from './DataTable'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { evidenceReason, fieldRecord, fieldText, readField, reasonFor } from '@/components/fieldState/fieldState'
import { formatMaxDigits } from '@/lib/serviceData'
import { isHhi } from './chartPrecision'

export default function KpiTiles({ chartData }: { chartData: Record<string, unknown> }) {
  const tiles = Array.isArray(chartData.tiles) ? chartData.tiles.map(fieldRecord) : []
  const proportion = fieldRecord(chartData.proportion)

  if (!tiles.length) return <p className="text-sm"><FieldValue state={{ kind: 'null', reason: evidenceReason(chartData) ?? 'No data available' }} /></p>

  const proportionChart = { ...proportion, type: 'stacked_bar' }
  return (
    <div>
      <dl aria-label={fieldText(chartData.title) ?? 'Key figures'} className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        {tiles.map((tile, index) => {
          const label = fieldText(tile.label) ?? `Figure ${index + 1}`
          const state = readField(tile, 'value', {
            unit: fieldText(tile.unit),
            reason: reasonFor(chartData, label) ?? reasonFor(chartData, 'tiles'),
            fallbackReason: evidenceReason(chartData),
          })
          return <div key={index} className="rounded-lg border border-border bg-muted/30 p-4 text-center">
            <dt className="text-sm text-muted-foreground">{label}</dt>
            <dd className="mt-1 text-lg font-semibold text-foreground">
              <FieldValue state={{ ...state, unit: undefined }} format={
                isHhi(`${label} ${state.unit ?? ''}`) || label.startsWith('Top operator share')
                  ? value => typeof value === 'number' ? formatMaxDigits(value, 1) : String(value)
                  : undefined
              } />
              {state.unit && <div className="mt-1 text-xs font-normal">{state.unit}</div>}
            </dd>
          </div>
        })}
      </dl>
      {Array.isArray(proportion.categories) && proportion.categories.length > 0 &&
        <div className="mt-4"><HorizontalBarChart chartData={proportionChart} /><ChartDataDisclosure chartData={proportionChart} /></div>}
    </div>
  )
}
