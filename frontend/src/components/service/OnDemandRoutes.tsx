import type { OnDemandRoute, SectionItem } from '@/api/types'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { evidenceReason, fieldPointer, fieldRecord, fieldText, readField, reasonFor } from '@/components/fieldState/fieldState'

const REASONS: Record<string, string> = {
  on_demand_service: 'On-demand service: runs only when booked, so it has no scheduled departures.',
}

function routeField(route: Partial<OnDemandRoute>, key: keyof OnDemandRoute) {
  return fieldText(route[key]) ?? <FieldValue state={{ kind: 'null', reason: 'Not supplied by the source.' }} />
}

/** Routes left out of the frequency rankings. Renders nothing when the section has no such field. */
export function OnDemandRoutes({ section }: { section: SectionItem }) {
  const { stats } = section
  const typed = section.fields?.[fieldPointer(['on_demand_routes'])]
  const supplied = 'on_demand_routes' in stats || !!typed || !!reasonFor(stats, 'on_demand_routes')
  if (!supplied || section.suppressed || stats.omit) return null
  const raw = stats.on_demand_routes
  const routes: Partial<OnDemandRoute>[] | undefined = Array.isArray(raw) ? raw.map(fieldRecord) : undefined
  return <section className="app-panel mt-4" aria-labelledby="on-demand-routes-heading">
    <h2 id="on-demand-routes-heading">On-demand routes{routes && ` (${routes.length.toLocaleString('en-GB')})`}</h2>
    <p>These routes are not in the frequency rankings.</p>
    {!routes ? <p><FieldValue state={readField({ ...stats, on_demand_routes: typed }, 'on_demand_routes', {
      fallbackReason: evidenceReason(section.chart_data) ?? 'The selected pack does not supply the on-demand route list.',
    })} /></p>
      : !routes.length ? <p>No on-demand routes in this scope.</p>
        : <div className="access-table-scroll max-h-96 overflow-y-auto" tabIndex={0} role="region" aria-label="On-demand route list">
          <table aria-labelledby="on-demand-routes-heading">
            <thead><tr><th>Route name</th><th>Route identifier</th><th>Why it is not ranked</th></tr></thead>
            <tbody>{routes.map((route, index) => <tr key={route.route_id ?? index}>
              <th scope="row">{routeField(route, 'route_short_name')}</th>
              <td className="[overflow-wrap:anywhere]">{routeField(route, 'route_id')}</td>
              <td>{REASONS[route.reason ?? ''] ?? routeField(route, 'reason')}</td>
            </tr>)}</tbody>
          </table>
        </div>}
  </section>
}
