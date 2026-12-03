import { ChartRenderer } from '@/components/charts/ChartRenderer'
import { finiteObservation, serviceNumber } from '@/lib/serviceData'

type Stats = Record<string, unknown>

function record(value: unknown): Stats {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Stats : {}
}

function display(value: unknown, digits = 2) {
  return finiteObservation(value) ? serviceNumber(value, digits) : 'Unavailable'
}

const flows = [
  ['additional_trips', 'Additional passenger journeys', 'journeys'],
  ['time_benefit', 'Passenger time benefit', 'money'],
  ['operating_cost', 'Operating cost', 'money'],
  ['fare_revenue', 'Fare revenue', 'money'],
  ['net_tonnes_saved', 'Net emissions saved', 'tCO₂e'],
  ['carbon_benefit', 'Carbon benefit', 'money'],
  ['external_benefit', 'Other external benefits', 'money'],
] as const

function Citation({ source }: { source: Stats }) {
  if (typeof source.url !== 'string' || !/^https?:\/\//.test(source.url)) return null
  return <><a className="app-text-link" href={source.url}>{String(source.source_title)}</a> · {String(source.table_page)}</>
}

export function BusAppraisal({ stats, chart = {} }: { stats: Stats; chart?: Stats }) {
  const cases = record(stats.sensitivity)
  const reasons = record(stats.unavailable)
  const source = record(stats.scheme_evidence)
  const currency = typeof stats.currency === 'string' ? stats.currency : ''
  const prices = finiteObservation(stats.price_year) ? ` · ${stats.price_year} prices` : ''
  const notes = Array.isArray(stats.qualifications) ? stats.qualifications.filter(n => typeof n === 'string') : []
  return <section className="app-panel">
    <h2>Bus scheme appraisal</h2>
    {stats.indicative === true && <strong>Indicative</strong>}
    {typeof stats.reason === 'string' && <p>{stats.reason}</p>}
    {notes.map(note => <p key={note}>{note}</p>)}
    {source.url != null && <p><Citation source={source} /></p>}
    {Object.keys(cases).length > 0 && <>
      <div className="access-table-scroll"><table aria-label="Opening-year appraisal">
        <caption>Opening-year changes{prices}</caption><thead><tr><th>Component</th><th>Central estimate</th></tr></thead>
        <tbody>{flows.map(([key, label, unit]) => <tr key={key}><th scope="row">{label}</th>
          <td>{display(stats[key])}{finiteObservation(stats[key]) && ` ${unit === 'money' ? currency : unit}/year`}
            {stats[key] == null && typeof reasons[key] === 'string' && <p>{String(reasons[key])}</p>}
          </td></tr>)}</tbody>
      </table></div>
      <div className="access-table-scroll"><table aria-label="Appraisal sensitivity">
        <caption>Discounted results over {display(stats.appraisal_years, 0)} years ({currency}{prices})</caption>
        <thead><tr><th>Case</th><th>PV benefits</th><th>PV costs</th><th>NPV</th><th>BCR</th><th>VfM category</th><th>Wider impacts (separate PV)</th></tr></thead>
        <tbody>{['low', 'central', 'high'].map(name => {
          const row = record(cases[name])
          return <tr key={name}><th scope="row">{name}{row.indicative === true && ' · Indicative'}</th>
            {['pv_benefits', 'pv_costs', 'npv', 'bcr'].map(key => <td key={key}>{display(row[key])}</td>)}
            <td>{typeof row.vfm_band === 'string' ? row.vfm_band : 'Unavailable'}</td><td>{display(row.wider_impact_pv)}</td></tr>
        })}</tbody>
      </table></div>
      {stats.country === 'france' && <p>The French public-funds ratio equals one plus NPV divided by discounted net public expenditure.</p>}
      {typeof reasons.vfm_band === 'string' && <p>{reasons.vfm_band}</p>}
      <details><summary>National appraisal parameters and sources</summary>
        <div className="access-table-scroll"><table><thead><tr><th>Parameter</th><th>Value</th><th>Unit</th><th>Price base</th><th>Source</th></tr></thead><tbody>
          {Object.entries(record(stats.parameter_sources)).map(([name, entry]) => {
            const p = record(entry)
            return <tr key={name}><th scope="row">{name.replaceAll('_', ' ')}</th><td>{JSON.stringify(p.value)}</td>
              <td>{String(p.unit)}</td><td>{String(p.price_base)}</td><td><Citation source={p} /></td></tr>
          })}
        </tbody></table></div>
      </details>
    </>}
    {chart.type != null && (chart.type !== 'gauge' || finiteObservation(stats.bcr)) && <ChartRenderer chartData={chart} />}
  </section>
}
