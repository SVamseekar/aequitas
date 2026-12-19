import type { SectionItem } from '@/api/types'
import { ChartRenderer } from '@/components/charts/ChartRenderer'
import { finiteObservation as finite } from '@/lib/serviceData'
import { formatPearsonCoefficient, formatPearsonProbability, pearsonLabels } from '@/lib/pearsonPresentation'
import { sectionField, sectionPresentation } from '@/lib/sectionPresentation'
import { ChartInsights } from './ChartInsights'
import { FieldValue } from '@/components/fieldState/FieldValue'

/** Native sample plot and full-filter statistics have deliberately distinct scopes. */
export function CorrelationRelationship({ section }: { section: SectionItem }) {
  const presentation=sectionPresentation(section,'england')
  const r=section.stats.r
  const { strength, direction } = pearsonLabels(section.stats, 'england')
  const association = [strength, direction === 'none' ? undefined : direction].filter(Boolean).join(' ') || 'stored'
  if(section.suppressed||section.stats.omit)return <section className='app-panel'><h2>{presentation.title}</h2><p>{typeof section.stats.omit_reason==='string'?section.stats.omit_reason:'This relationship is unavailable for the selected filter. No point positions or statistics are inferred.'}</p></section>
  return <article className='correlation-relationship evidence-featured' data-section={section.section_id}>
    <section className='app-panel'><h2>{presentation.title}</h2><p>Stored area-level relationship · source units retained.</p><div className='evidence-chart'><ChartRenderer chartData={{...presentation.chartData,height:260,show_summary:false,point_color:'#8eac83',point_opacity:.45,point_radius:2,line_color:'#d65b2d'}} /></div></section>
    <aside className='app-panel evidence-statistics'><h2>Correlation (Pearson’s r)</h2><strong className='correlation-value'><FieldValue state={sectionField(section, 'r')} format={value => formatPearsonCoefficient(value, 'england')} /></strong><ChartInsights title={null} items={finite(r)?[`A **${association}** relationship between the plotted measures. This is an association, not a causal effect.`]:[]} />
      <dl><div><dt>Observations</dt><dd><FieldValue state={sectionField(section, 'n')} /></dd></div>
        <div><dt>p-value</dt><dd><FieldValue state={sectionField(section, 'p_value')} format={value => formatPearsonProbability(value, 'england')} /></dd></div></dl>
      <p className='correlation-method'>Statistics describe the full selected filter. The plot shows the supplied display sample. Association does not establish causation.</p>
      <details><summary>Interpretation and source units</summary><p>{presentation.interpretation}</p><p>England BODS schedules · Census 2021 LSOAs · IMD 2025.</p></details>
    </aside>
  </article>
}
