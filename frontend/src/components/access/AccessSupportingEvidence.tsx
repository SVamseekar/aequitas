import type { SectionItem } from '@/api/types'
import { ChartRenderer } from '@/components/charts/ChartRenderer'
import { ChartInsights } from '@/components/dimension/ChartInsights'
import {
  AomProvenance, EvidenceDetails, EvidenceNotes, EvidenceSources, EvidenceValue,
} from '@/components/evidence/EvidenceBlocks'
import { evidenceHasValue, evidenceText, missingEvidence, sectionMetric, type EvidenceMetric } from '@/components/evidence/evidenceFields'
import { evidenceReason, fieldText } from '@/components/fieldState/fieldState'
import { sectionPresentation } from '@/lib/sectionPresentation'
import { modelFeatureLabel } from '@/lib/modelLabels'
import { serviceNumber as number } from '@/lib/serviceData'

function ServicePrediction({ section }: { section: SectionItem }) {
  const s = section.stats
  const p = sectionPresentation(section, 'england')
  return <div className="access-supporting-evidence">
    <div className="access-supporting-main">
      <section className="app-panel"><h2>Bus-service prediction from demographics</h2>
        <p>National Random Forest predicting log1p(trips per capita).</p>
        <ChartRenderer chartData={{ ...p.chartData, height: 300, palette: ['#6a98b6'] }} />
      </section>
      <aside className="app-panel"><h3>Model overview</h3><dl className="network-summary">
        {[
          ['Model type', 'Random Forest'], ['R² (held-out)', number(s.r2, 4)],
          ['Number of predictors', number(s.n_features)],
          ['Top predictor', typeof s.top_feature === 'string' ? modelFeatureLabel(s.top_feature) : '—'],
          ['Importance', `${number(s.top_importance, 4)} (mean |SHAP|)`],
        ].map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
      </dl><ChartInsights section={section} /></aside>
    </div>
    <div className="access-supporting-source app-panel">
      <section><h3>Source and model details</h3><dl>
        <div><dt>Data pack</dt><dd>England BODS schedules</dd></div>
        <div><dt>Population</dt><dd>Census 2021 LSOAs</dd></div>
        <div><dt>Deprivation</dt><dd>IMD 2025</dd></div>
        <div><dt>Model target</dt><dd>log1p(trips per capita)</dd></div>
      </dl></section>
      <section><h3>Interpretation</h3><p>{p.interpretation}</p></section>
    </div>
  </div>
}

export function AccessSupportingEvidence({ section }: { section: SectionItem }) {
  const s = section.stats
  if (section.suppressed || s.omit) return <section className="app-panel">
    <h2>Gap evidence</h2>
    <EvidenceValue field={missingEvidence(evidenceReason(s) ?? evidenceReason(section.chart_data))} />
  </section>
  if (section.section_id === 'a8_coverage_prediction') return <ServicePrediction section={section} />

  const screen = section.scheme_screen?.fields
  const legacyAnnual = !screen && ('total_annual_cost_m' in s || section.fields?.['/total_annual_cost_m'] !== undefined) &&
    !('people_gap' in s) && !section.fields?.['/people_gap']
  const { chartData } = sectionPresentation(section, '')
  const observed = (key: string) => section.fields?.[`/${key}`] ?? (key in s ? sectionMetric(section, key) : undefined)
  const screenCostUnit = evidenceText(screen?.['/unit'])
  const proximity = !screen && observed('national_pct_covered') !== undefined
  const populationLabel = evidenceText(observed('people_gap_label')) ??
    (proximity ? 'People in the gap to national stop coverage' : 'People in the reported gap')
  const field = (key: string, label: string, unit?: string, digits?: number): EvidenceMetric[] => {
    const value = screen?.[`/${key}`] ?? observed(key)
    return value ? [{ label, field: value, unit, digits }] : []
  }
  const target = screen?.['/target_trips_per_capita'] ?? observed('target')
  const annual = observed('total_annual_cost_m')
  const note = evidenceText(observed('note'))
  const screenCost = field('annual_operating_cost_eur', 'Indicative annual cost', 'EUR/year', 2)
  const currency = evidenceText(observed('currency'))
  const below = [
    ...field('pct_below', 'Share of areas below target', '%', 1),
    ...field('n_below', 'Areas below target', 'areas'),
    ...field('people_gap', populationLabel, 'people'),
    ...field('mean_gap', 'Mean gap', 'trips per capita', 2),
    ...field('n_iris_scored', 'IRIS with observed service'),
    ...field('n_iris_null_tpc', 'IRIS without observed service'),
    ...field('national_pct_covered', 'National population within 400 m', '%', 1),
    ...field('local_pct_covered', 'Selected population within 400 m', '%', 1),
  ]
  const cost = [
    ...field('opex_eur', 'Full-scope operating cost', screenCostUnit, 2),
    ...field('covered_opex_eur', 'Priced-cohort operating cost', screenCostUnit, 2),
    ...(!screen?.['/covered_opex_eur'] && screen?.['/opex_eur']?.state === 'null'
      ? [{ label: 'Priced-cohort operating cost', field: missingEvidence('The selected pack does not supply a priced-cohort cost.') }]
      : []),
    ...(screenCost.length ? screenCost : [{
      label: 'Indicative annual cost',
      field: annual ?? missingEvidence(note ?? evidenceReason(s) ?? fieldText(section.chart_data.empty_reason)), unit: 'million / year', digits: 1,
      prefix: currency === 'EUR' ? '€' : currency === 'GBP' || legacyAnnual ? '£' : currency && `${currency} `,
    }]),
    ...field('weekday_departure_gap', 'Departure gap', 'departures per reference weekday'),
    ...field('covered_weekday_departure_gap', 'Priced departure gap', 'departures per reference weekday'),
    ...field('additional_vehicle_runs', 'Additional vehicle runs'),
    ...field('covered_additional_vehicle_runs', 'Priced additional vehicle runs'),
    ...field('additional_vehicle_km', 'Additional service', 'vehicle-km'),
    ...field('covered_additional_vehicle_km', 'Priced additional service', 'vehicle-km'),
    ...field('missing_route_length_iris_count', 'IRIS without route lengths'),
    ...field('no_boarding_pattern_iris_count', 'IRIS without a boarding pattern'),
    ...field('priced_iris_using_route_parquet', 'Priced IRIS using route lengths'),
    ...field('priced_iris_using_stop_distances', 'Priced IRIS using stop distances'),
    ...field('unit_rate_eur_per_vehicle_km', 'Operating cost rate', 'EUR/vehicle-km', 2),
  ]
  return <div className="access-supporting-evidence">
    <div className="access-supporting-main">
      <section className="app-panel"><h2>{proximity ? 'Gap to national stop coverage'
        : typeof s.title === 'string' && s.title ? s.title : 'Gap to the service target'}</h2>
        <EvidenceDetails metrics={[
          ...(target ? [{ label: 'Service target', field: target, unit: 'trips per capita', digits: 3 }] : []),
          ...field('target_method', 'Target and population basis'),
          ...field('target_description', 'Service target basis'),
        ]} />
        <ChartRenderer chartData={Object.keys(chartData).length ? { ...chartData, height: 300,
          ...(legacyAnnual && evidenceHasValue(annual) ? { color_by: 'rank', palette: ['#de7546', '#e9b779', '#bac698', '#7fa27d'] } : {}) } : {}} />
      </section>
      <aside className="app-panel"><h3>Selected population and service</h3>
        <EvidenceDetails metrics={below} />
        {cost.length > 0 && <><h3>Operating cost and priced service</h3><EvidenceDetails metrics={cost} /></>}
      </aside>
    </div>
    <section className="app-panel"><h3>Sources and assumptions</h3>
      {legacyAnnual && <p>England BODS schedules, Census 2021 LSOAs and IMD 2025.</p>}
      <EvidenceNotes fields={screen} legacy={s} />
      {note && (annual || screenCost.length > 0) && <p>{note}</p>}
      <EvidenceDetails metrics={[...field('opening_year', 'Opening year', undefined, 0), ...field('price_year', 'Price year', undefined, 0)].map(metric => ({ ...metric, grouping: false }))} />
      <EvidenceSources fields={screen} arrays={['cost_sources']} />
      <AomProvenance fields={screen} />
    </section>
  </div>
}
