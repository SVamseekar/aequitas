import { ChartInsights } from '@/components/dimension/ChartInsights'
import type { SectionItem } from '@/api/types'
import { ChartRenderer } from '@/components/charts/ChartRenderer'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { evidenceReason } from '@/components/fieldState/fieldState'
import { sectionField, sectionPresentation, sectionStatDisplayDigits } from '@/lib/sectionPresentation'
import { roundDisplay } from '@/lib/serviceData'

const fitMetrics = [
  ['r2', 'R² (model fit)'],
  ['n_features', 'Number of features'],
  ['top_importance', 'Leading feature importance'],
] as const

export function CorrelationModel({ section, country = 'england' }: { section: SectionItem; country?: string }) {
  const fit = section.section_id === 'g3_coverage_model'
  const chart = sectionPresentation(section, country).chartData
  const england = country === 'england'
  const reason = evidenceReason(section.chart_data) ?? evidenceReason(section.stats)
  const hasFitChart = fit && chart.type === 'scatter_regression' && Array.isArray(chart.data) && chart.data.length > 0
  return <div className="network-page correlation-model">
    {fit && <div className="service-metrics">
      {fitMetrics.map(([key, label]) => <section className="app-panel" key={key}>
        <h2>{label}</h2>
        <strong><FieldValue state={sectionField(section, key)} format={value => {
          if (typeof value !== 'number' || key === 'n_features') return String(value)
          const digits = sectionStatDisplayDigits(section.section_id, key, country) ?? 4
          return (roundDisplay(value, digits) ?? value).toFixed(digits)
        }} /></strong>
      </section>)}
      <section className="app-panel"><h2>Target variable</h2><strong>
        {england ? 'log1p(trips per capita)' : <FieldValue state={sectionField(section, 'r2_scale')} />}
      </strong></section>
    </div>}
    <div className="network-main">
      <section className="app-panel">
        <h2>{fit ? 'Model fit: predicted versus observed' : 'Feature importance (SHAP)'}</h2>
        {fit && !hasFitChart ? <div className="model-fit-unavailable">
          <h3>Fit scatter not stored for this pack</h3>
          <p><FieldValue state={{ kind: 'null', reason: reason ?? 'No predicted-versus-observed points are supplied.' }} /></p>
        </div> : <ChartRenderer chartData={{ ...chart, height: 260, show_summary: false, bar_color: '#819d79' }} />}
      </section>
      <aside>
        <section className="app-panel"><ChartInsights section={section} country={country} /></section>
        <section className="app-panel mt-4">
          <h2>Model scope and sources</h2>
          {england ? <p>National Random Forest regression on log1p(trips per capita). Region and area filters do not refit this model. England BODS schedules · Census 2021 LSOAs · IMD 2025.</p>
            : <dl className="network-summary">
              <div><dt>Areas used in fit</dt><dd><FieldValue state={sectionField(section, 'n_iris')} /></dd></div>
              <div><dt>Fit method</dt><dd><FieldValue state={sectionField(section, 'fit_method')} /></dd></div>
              <div><dt>Model geography</dt><dd><FieldValue state={sectionField(section, 'model_scope')} /></dd></div>
              <div><dt>Area type</dt><dd><FieldValue state={sectionField(section, 'area_type_scope')} /></dd></div>
            </dl>}
          <p>Feature importance describes predictive associations. It does not establish causal effects.</p>
        </section>
      </aside>
    </div>
  </div>
}
