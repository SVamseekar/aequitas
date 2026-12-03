import { BusAppraisal } from './BusAppraisal'
import { ChartInsights } from '@/components/dimension/ChartInsights'
import type { SectionItem } from '@/api/types'
import { useSections } from '@/api/hooks'
import { ChartRenderer } from '@/components/charts/ChartRenderer'
import { economyMetrics } from '@/lib/economicPresentation'
import { finiteObservation as finite, serviceNumber as number } from '@/lib/serviceData'

function FactorRow({country,name,method}:{country:string;name:string;method:string}) {
  const query=useSections('economic','all','all',country,'','bus')
  const stats=query.data?.sections.find(row=>row.section_id==='j2_bcr')?.stats
  return <tr><th scope='row'>{name}</th><td>{method}</td><td>{query.isPending?'Loading…':query.error||!stats?'Unavailable':finite(stats.bcr)?'Stored BCR supplied':'Unavailable'}</td><td>{typeof stats?.reason==='string'?stats.reason:'No additional source reason supplied.'}</td></tr>
}

export function EconomicEvidence({section}:{section:SectionItem}) {
  const id = section.section_id
  const metrics = economyMetrics(section)
  const cards = <div className="plan-metrics">{metrics.map(row => <section className="app-panel" key={row.label}>
    <h2>{row.label}</h2><strong>{row.value}</strong><p>{row.unit}</p></section>)}</div>
  if (id === 'j1_economic_value' || id === 'j2_bcr') {
    const value = id === 'j1_economic_value' ? section.stats.annual_benefit : section.stats.bcr
    if (!finite(value)) {
      const { reason, ...details } = section.stats
      const storedMessage = section.chart_data.empty_reason
      const explanation = typeof reason === 'string' && reason.trim()
        ? reason : 'A cited scheme appraisal is required for this scope.'
      const emptyReason = typeof storedMessage === 'string' && storedMessage.trim()
        ? storedMessage : `Appraisal unavailable: ${explanation}`
      return <div className="network-page economic-evidence">{cards}
        <section className="app-panel"><ChartRenderer chartData={{ empty_reason: emptyReason }} /></section>
        <BusAppraisal stats={details} />
      </div>
    }
    return <div className="network-page economic-evidence">{cards}<BusAppraisal stats={section.stats} chart={section.chart_data} /></div>
  }
  const priority = id === 'j4_investment_priority'
  const title = priority ? 'Regional investment prioritisation' : 'Carbon reduction from modal shift'
  const chartData = { ...section.chart_data, title, order: 'source', ...(priority
    ? { x_label: 'Investment gap (£ / year)', color_by: 'rank', palette: ['#e9b999','#d77f52','#b7532a'] }
    : { palette: ['#819d79'] }) }

  return <div className='network-page economic-evidence'>{cards}
    <div className="network-main"><section className="app-panel"><h2>{title}</h2><ChartRenderer chartData={chartData} /></section>
      <aside className="app-panel"><ChartInsights section={section} /><h2>Inputs and interpretation</h2>
      {priority ? <p>Higher investment gaps indicate greater modelled need.</p> : <p>Source carbon price £{number(section.stats.carbon_price,2)} per tonne. Modelled modal-shift trips {number(section.stats.modal_shift_trips,2)} per year.</p>}
      <p>England BODS schedules, Census 2021 population and IMD 2025 deprivation context.</p></aside></div>
    <details className='app-panel mt-4'><summary>Stored model assumptions and scalar inputs</summary><div className='access-table-scroll'><table aria-label='Stored economic inputs'><thead><tr><th>Source field</th><th>Source value (native unit)</th></tr></thead><tbody>{Object.entries(section.stats).filter(([,value])=>typeof value==='string'||typeof value==='number'||value===null).map(([key,value])=><tr key={key}><th scope='row'>{key}</th><td>{value===null?'—':String(value)}</td></tr>)}</tbody></table></div></details>
    {priority&&<section className='app-panel mt-4'><h2>Current national method availability</h2><p>Separate current national extracts, independent of this page's selected region and network date. Country appraisal methods and currency factors are not transferred between countries.</p><div className='access-table-scroll'><table aria-label='Country appraisal availability'><thead><tr><th>Country</th><th>Method context</th><th>Stored currency appraisal</th><th>Source reason</th></tr></thead><tbody><FactorRow country='ireland' name='Ireland' method='CAF / PAG' /><FactorRow country='netherlands' name='Netherlands' method='MKBA' /><FactorRow country='france' name='France' method='Quinet' /></tbody></table></div></section>}
  </div>
}
