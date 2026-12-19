import type { SectionItem } from '@/api/types'
import { ChartRenderer } from '@/components/charts/ChartRenderer'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { evidenceReason, fieldText } from '@/components/fieldState/fieldState'
import { sectionField, sectionPresentation } from '@/lib/sectionPresentation'
import { formatPearsonCoefficient } from '@/lib/pearsonPresentation'

export function CorrelationDomains({ sections, country = 'england' }: { sections: SectionItem[]; country?: string }) {
  return <div className="correlation-domains">
    <p>Axes retain their source units. Associations are descriptive.</p>
    <div className="correlation-domains-grid">{sections.map(section => {
      const { chartData } = sectionPresentation(section, country)
      const { stats } = section
      const x = fieldText(chartData.x_label) ?? fieldText(stats.x_label) ?? 'Source predictor'
      const y = fieldText(chartData.y_label) ?? fieldText(stats.y_label) ?? 'Source service measure'
      return <section className="app-panel" key={section.section_id} data-section={section.section_id}>
        <h2>{x} and {y}</h2>
        <dl className="network-summary">
          <div><dt>Paired observations</dt><dd><FieldValue state={sectionField(section, 'n')} /></dd></div>
          <div><dt>Pearson’s r</dt><dd><FieldValue state={sectionField(section, 'r')} format={value => formatPearsonCoefficient(value, country)} /></dd></div>
        </dl>
        {chartData.type && !stats.omit
          ? <ChartRenderer chartData={{ ...chartData, height: 250, show_summary: false, point_color: '#8eac83', point_opacity: .45, point_radius: 2, line_color: '#d65b2d' }} />
          : <p><FieldValue state={{ kind: 'null', reason: evidenceReason(stats) ?? evidenceReason(chartData) }} /></p>}
      </section>
    })}</div>
    {!sections.length && <p className="app-panel"><FieldValue state={{ kind: 'null', reason: 'No domain relationships are stored for this filter.' }} /></p>}
  </div>
}
