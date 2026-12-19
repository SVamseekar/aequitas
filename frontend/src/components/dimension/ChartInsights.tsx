import type { SectionItem } from '@/api/types'
import { chartFieldInsights, chartInsights } from '@/lib/chartInsights'
import { statLabel } from '@/lib/constants'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { Markdown } from '@/components/shared/Markdown'

export function ChartInsights({
  section, country = 'england', items, title = 'Key points', className = '', showFieldStates = true,
}: {
  section?: SectionItem
  country?: string
  items?: string[]
  title?: string | null
  className?: string
  showFieldStates?: boolean
}) {
  const points = items ?? (section ? chartInsights(section, country) : [])
  const fields = section && showFieldStates ? chartFieldInsights(section) : []
  if (!points.length && !fields.length) return null
  return <section className={`chart-insights ${className}`} aria-label={title ?? 'Chart insight'}>
    {title && <h3>{title}</h3>}
    {points.length > 0 && <ul>{points.map((point, index) => <li key={index}><Markdown content={point} /></li>)}</ul>}
    {fields.length > 0 && <dl className="mt-2 space-y-2">{fields.map(({ key, name, group, state }) => <div key={key}>
      <dt className="font-medium">{group && `${group.replaceAll('_', ' ')} · `}{statLabel(name, country)}</dt>
      <dd><FieldValue state={state} /></dd>
    </div>)}</dl>}
  </section>
}
