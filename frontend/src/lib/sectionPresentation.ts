import type { SectionItem } from '@/api/types'
import { coveragePresentation } from './coverage'
import { HIDDEN_STAT_KEYS } from './constants'
import { pearsonDigits, pearsonLabels, pearsonPDigits } from './pearsonPresentation'
import { displayedDistributionSkew, finiteObservation } from './serviceData'
import { evidenceReason, fieldPointer, fieldRecord, fieldText, indexFieldPaths, isFieldEnvelope, readField, reasonFor, type FieldState } from '@/components/fieldState/fieldState'

interface Presentation { title?: string; interpretation?: string; chartData: Record<string, unknown> }

/** Label stored exhibits by their actual measure; never replace observations. */
export function sectionPresentation(section: SectionItem, country: string): Presentation {
  let chartData = sectionChartData(section)
  if (chartData.type === 'scatter_regression') {
    const summary = sectionField(section, 'p_value')
    const stored = readField(chartData, 'p_value', { reason: summary.reason })
    const probability = finiteObservation(summary.value) ? summary.value : stored.value
    chartData = {
      ...chartData,
      pearson_country: country,
      p_value: finiteObservation(probability) ? probability : null,
      ...(!finiteObservation(probability) && stored.reason && { p_value_reason: stored.reason }),
    }
    if (typeof section.stats.r === 'number' && typeof section.stats.strength === 'string') {
      chartData.r = section.stats.r
    }
  } else if (chartData.type === 'shap_bar') {
    chartData = { ...chartData, pearson_country: country }
  }
  const housing = fieldRecord(chartData.social_housing)
  if (housing.type === 'scatter_regression') {
    chartData = { ...chartData, social_housing: { ...housing, pearson_country: country } }
  }
  if (country !== 'england') {
    if (section.section_id === 'd7_deprivation_urban_rural' && chartData.type === 'heatmap') {
      chartData = { ...chartData, measure: 'population_400m_pct', height: 236 }
    }
    if (country === 'france' && section.section_id === 'f3_ethnic_access') {
      return { title: 'Immigrés share and stop density', interpretation: 'This INSEE measure describes origin (immigrés), rather than ethnicity. The association is at area level and does not establish causation.', chartData: { ...chartData, title: 'Immigrés share and stop density', x_label: 'Immigrés share (origin)' } }
    }
    if (country === 'netherlands' && section.section_id === 'f3_ethnic_access') {
      return { title: 'Herkomst buiten Europa and stop density', interpretation: 'CBS herkomst buiten Europa describes origin, rather than ethnicity. The association is at area level and does not establish causation.', chartData: { ...chartData, title: 'Herkomst buiten Europa and stop density', x_label: 'Herkomst buiten Europa share (origin)' } }
    }
    return { chartData }
  }
  if (chartData.type === 'shap_bar') chartData = { ...chartData, r2_digits: 3 }
  if (['d8_feature_importance','g3_coverage_model','g4_shap'].includes(section.section_id)) return {
    title: section.section_id === 'g3_coverage_model' ? 'National model fit' : 'Predictive feature importance',
    interpretation: 'National Random Forest regression target: log1p(trips per capita). Held-out model fit and SHAP importance describe predictive associations, not causal effects. Region and area filters do not refit this model. Unexplained variance does not identify policy effects.',
    chartData: {...chartData,title:'Predictive feature importance'},
  }
  if (section.dimension === 'correlations' && chartData.type === 'scatter_regression') {
    const x = typeof chartData.x_label === 'string' ? chartData.x_label : 'Source predictor'
    const y = typeof chartData.y_label === 'string' ? chartData.y_label : 'Source service measure'
    const title = `${x} and ${y}`
    return {title,interpretation:`Area-level association within England. ${x} and ${y} retain the source units; scheduled trips and stop density are distinct from binary proximity. The plot is the supplied display sample, while the correlation and observation count describe the full selected filter. Correlation does not establish causation.`,chartData:{...chartData,title}}
  }
  const definitions: Record<string, [string, string, string?]> = {
    a3_walking_distance: [coveragePresentation(country).title, `${coveragePresentation(country).definition} The separately reported population with zero access is a population sum. This is distinct from travel-time accessibility.`],
    f1_gini: ['Distribution of service across the population', 'The Lorenz curve orders people by trips per capita, lowest first. The equality diagonal indicates equal service distribution. Gini, Palma and the deprivation concentration index describe different distributions and are not directly comparable.'],
    f2_disparity_ratio: ['Scheduled service by deprivation', 'Mean scheduled trips per capita by in-country IMD decile: 1 is most deprived and 10 least deprived. The disparity ratio is least-deprived divided by most-deprived. This area-level association does not imply causation.', 'Trips per capita'],
    f3_ethnic_access: ['Bus access by ethnicity', 'Each plotted point represents one area in the stored sample. The correlation describes the area-level association between Non-White population share and bus stops per 1,000 residents. It does not establish an individual-level or causal relationship.'],
    f5_rural_penalty: ['Rural service quality gap', 'Regional urban and rural service quality indices use SQI points. The relative gap compares rural SQI with urban SQI. London has no rural LSOAs under the official classification; its rural observation is unavailable.', 'Service Quality Index (points)'],
    f6_equitable_regions: ['Regional vulnerability', 'Additional warehouse exhibit; the metric is vulnerability index. A lower index indicates lower vulnerability. This measure is not Gini. The reference line is the selected warehouse average.', 'Vulnerability index'],
    a1_route_density: ['Route count by region', 'Additional warehouse exhibit. Values are route counts by region, rather than routes per square kilometre.', 'Routes'],
    a2_stop_density: ['Stop density by region', 'Stops per 1,000 residents. This inventory measure does not indicate service frequency or passenger demand.', 'Stops per 1,000 population'],
    a4_coverage_equity: ['Service distribution', 'This additional warehouse exhibit describes the distribution of trips per capita. It overlaps Equity and is not a binary stop-coverage measure. Open Equity for the primary distribution view.'],
    a6_urban_rural_gap: ['Urban/rural service gap', 'Mean trips per capita by region and settlement type. This measure differs from both 400 m stop coverage and the rural SQI gap. London rural is unavailable under the official classification.', 'Mean trips per capita'],
    a7_investment_gap: ['Gap to the national median', 'Indicative annual investment to reach the stated national-median service target. The source uses an unverified proxy cost of £500 per LSOA per unit of gap per year (COST-004); this is not an approved appraisal or benefit-cost ratio.', 'Indicative investment gap (£m / year)'],
    a8_coverage_prediction: ['Bus service from demographics', 'National Random Forest model of log1p(trips per capita), evaluated on a held-out test set. Region and area filters do not refit this model. SHAP importance describes predictive associations, not causal policy effects; unexplained variance cannot be attributed to policy choices.'],
    b5_frequency_deprivation: ['Service quality and deprivation', 'IMD score and scheduled Service Quality Index describe an area-level association within England. Higher IMD score indicates greater deprivation; higher SQI indicates better scheduled service quality. Correlation does not establish causation. The plot contains the supplied display sample; summary statistics describe the full selected filter.'],
    c5_length_vs_frequency: ['Route length and stop count', 'Each plotted observation represents a route, not a small area. Stop count is a geometric proxy and does not measure buses per hour, scheduled departures or passenger demand. Correlation does not establish causation. The plotted display sample is separate from the full route sample count.'],
    d7_deprivation_urban_rural: ['Urban minus rural service quality by deprivation decile', 'Stored Urban minus Rural Service Quality Index gap by in-country IMD decile. Positive values mean urban areas have higher SQI. Decile 1 is most deprived and 10 least deprived. This is an association, not a causal effect; the gap is in SQI points, not coverage percentage.'],
  }
  const definition = definitions[section.section_id]
  if (!definition) return { chartData }
  chartData = { ...chartData, title: definition[0], ...(definition[2] ? { x_label: definition[2] } : {}) }
  if (section.section_id === 'a1_route_density') chartData = { ...chartData, palette: ['#819d79'] }
  if (section.section_id === 'a2_stop_density') chartData = { ...chartData, palette: ['#6a98b6'] }
  if (section.section_id === 'f6_equitable_regions') chartData = { ...chartData, order: 'ascending' }
  if (section.section_id === 'c5_length_vs_frequency') chartData = {...chartData,x_label:'Route length (km)',y_label:'Stops per route (not measured frequency)'}
  if (section.section_id === 'd7_deprivation_urban_rural' && Array.isArray(chartData.data)) {
    const rows=[...chartData.data as {label:string;value:number}[]].sort((a,b)=>Number(a.label.replace(/\D/g,''))-Number(b.label.replace(/\D/g,'')))
    const maximum=Math.max(1,...rows.filter(row=>typeof row.value==='number'&&Number.isFinite(row.value)).map(row=>Math.abs(row.value)))
    chartData={...chartData,data:rows,order:'source',x_domain:[-maximum*1.1,maximum*1.1],reference_rules:[0],x_label:'Urban − rural SQI gap (points)',palette:['#6a98b6']}
  }
  if (section.section_id === 'f5_rural_penalty' || section.section_id === 'a6_urban_rural_gap') {
    chartData = { ...chartData, orientation: 'vertical', sqi_scale: section.section_id === 'f5_rural_penalty' }
    const categories = Array.isArray(chartData.categories) ? chartData.categories : []
    const london = categories.findIndex(label => label === 'London')
    if (london >= 0 && Array.isArray(chartData.series)) {
      chartData = { ...chartData, series: chartData.series.map(raw => {
        if (!raw || typeof raw !== 'object') return raw
        const series = raw as Record<string, unknown>
        if (series.name !== 'Rural') return series
        const field = Array.isArray(series.values) ? 'values' : 'data'
        const values = series[field]
        return Array.isArray(values) ? { ...series, [field]: values.map((value, index) => index === london ? null : value) } : series
      }) }
    }
  }
  return { title: definition[0], interpretation: definition[1], chartData }
}

function sectionChartData(section: SectionItem): Record<string, unknown> {
  const rawChart = section.chart_data
  const chart = section.chart_fields ? mergeChartFields(rawChart, section.chart_fields) : rawChart
  const stats = section.stats
  const reason = evidenceReason(stats)
  let data = chart.data
  // The ranking plot only ships observed entries. Keep the supplied unobserved régions in its table.
  if (section.section_id === 'b1_frequency' && chart.type === 'horizontal_bar' && Array.isArray(data) && Array.isArray(stats.by_région)) {
    const observed = new Set(data.map(row => fieldRecord(row).label))
    data = [...data, ...stats.by_région.map(fieldRecord).filter(row => row.value == null && !observed.has(row.name)).map(row => ({
      ...row, label: row.name, value: null, reason: reasonFor(stats, 'by_région') ?? reason,
    }))]
  }
  const heatmap = section.section_id === 'd7_deprivation_urban_rural' && Array.isArray(chart.values)
  const type = !chart.type && heatmap ? 'heatmap' : chart.type
  const axes = heatmap && !chart.x_labels && !chart.y_labels ? {
    x_labels: ['Urban', 'Rural'],
    y_labels: (chart.values as unknown[]).map((_, index) => `D${index + 1}`),
  } : {}
  const reasons = fieldRecord(stats.unavailable)
  if (type === chart.type && !heatmap && !reason && data === chart.data && !Object.keys(reasons).length) return chart
  return {
    ...chart,
    ...axes,
    ...(type ? { type } : {}),
    ...(data !== undefined ? { data } : {}),
    ...(reason && !chart.reason ? { reason } : {}),
    ...(Object.keys(reasons).length ? {
      unavailable: { ...reasons, ...fieldRecord(chart.unavailable) },
    } : {}),
  }
}

// Typed chart fields are indexed against the source order, before presentation reshapes any rows.
function mergeChartFields(chart: Record<string, unknown>, fields: Record<string, unknown>) {
  const chartRows = new Set(['data', 'values', 'z', 'series', 'features', 'groups', 'curve_points', 'markers', 'tiles', 'value', 'social_housing', 'proportion'])
  const keysByParent = indexFieldPaths(fields)
  function merge(raw: unknown, path: string[]): unknown {
    const annotation = fieldRecord(fields[fieldPointer(path)])
    if (annotation.state === 'null' || annotation.state === 'partial' || annotation.state === 'range') {
      return { ...annotation, unit: fieldText(annotation.unit) ?? fieldText(fieldRecord(raw).unit) }
    }
    if (Array.isArray(raw)) return raw.map((value, index) => merge(value, [...path, String(index)]))
    if (!raw || typeof raw !== 'object') return raw
    const row = fieldRecord(raw)
    const extra = (keysByParent.get(fieldPointer(path)) ?? []).filter(key => !(key in row))
    return Object.fromEntries([...Object.keys(row), ...extra].map(key => [key, merge(row[key], [...path, key])]))
  }
  return Object.fromEntries(Object.entries(chart).map(([key, raw]) => [key, chartRows.has(key) ? merge(raw, [key]) : raw]))
}

/** Decimal precision used by section detail labels. */
export function sectionStatDisplayDigits(sectionId: string, key: string, country: string): number | undefined {
  if (key === 'palma') return 3
  if (key === 'concentration_index') return 4
  if (key === 'r2') return country === 'england' ? 3 : 4
  if (['f1_gini', 'a4_coverage_equity'].includes(sectionId) && key === 'gini') return 4
  if (key === 'r') return pearsonDigits(country)
  if (key === 'p_value' && /^(a8_|b5_|c5_|d[1-5]_|d8_|d9[a-e]_|f3_|g3_|g4_)/.test(sectionId)) {
    return pearsonPDigits(country)
  }
  if (['c3_operator_hhi', 'bsa2_operator_concentration'].includes(sectionId)
      && ['hhi', 'top_operator_share', 'top_agency_share_pct'].includes(key)) return 1
  if (country === 'france' && sectionId === 'bsa1_franchising_readiness'
      && ['value', 'national_avg', 'vs_national_pct'].includes(key)) {
    return key === 'vs_national_pct' ? 1 : 2
  }
  if (country === 'france' && sectionId === 'bsa3_tier_distribution' && key === 'top_score') return 2
  if (country !== 'england' && country !== 'france') return undefined
  if (sectionId === 'f2_disparity_ratio') {
    if (['ratio', 'most_deprived_value', 'least_deprived_value'].includes(key)) return country === 'england' ? 1 : 2
    if (key === 'bottom_20_pct') return 1
  }
  if (['c1_route_length', 'c2_stops_per_route'].includes(sectionId)) {
    if (key === 'cv') return 3
    if (['mean', 'median', 'std', 'iqr', 'p10', 'p90'].includes(key)) return 2
  }
  if (['a6_urban_rural_gap', 'f5_rural_penalty'].includes(sectionId) && key === 'gap_pct') return 1
  if (sectionId === 'c4_urban_rural_routes'
      && ['urban_value', 'rural_value', 'pct_mixed', 'pct_cross_la', 'pct_cross_aom'].includes(key)) return 1
  if (sectionId === 'c7_network_topology'
      && ['mean_length', 'median_length', 'pct_cross_la', 'pct_cross_aom'].includes(key)) return 1
  return undefined
}

export interface PresentedField {
  key: string
  name: string
  group?: string
  state: FieldState
}

const statMetadata = new Set(['unavailable', 'partial', 'omit_reason', 'scheme_screen', 'appraisal'])

/** Keep a nested field's identity and reason with its source group. */
export function sectionFields(section: SectionItem, featured = false, country?: string): PresentedField[] {
  const chartReason = evidenceReason(section.chart_data)
  const typed = section.fields ?? {}
  const keysByParent = indexFieldPaths(typed)
  function collect(record: Record<string, unknown>, path: string[] = [], inheritedReason = chartReason): PresentedField[] {
    const labels = country === undefined ? {} : pearsonLabels(record, country)
    const unavailable = fieldRecord(record.unavailable)
    const keys = new Set([
      ...Object.keys(record), ...Object.keys(unavailable), ...(keysByParent.get(path.length ? fieldPointer(path) : '') ?? []),
    ])
    const scopeReason = evidenceReason(record) ?? inheritedReason
    return [...keys].flatMap(name => {
      const value = record[name]
      const reason = reasonFor(record, name)
      if (statMetadata.has(name) || (HIDDEN_STAT_KEYS.has(name) && !reason && !(featured && name === 'n_lsoas'))) return []
      if (name === 'n_observations' && record.n === value && !reason) return []
      if (Array.isArray(value)) return []
      const nested = fieldRecord(value)
      if (Object.keys(nested).length && !isFieldEnvelope(value)) {
        if ('best' in nested) return []
        return collect(nested, [...path, name], reason ?? scopeReason)
      }
      if (value && typeof value === 'object' && !isFieldEnvelope(value)) return []
      const unit = ['value', 'national_avg', 'urban_value', 'rural_value', 'most_deprived_value', 'least_deprived_value'].includes(name)
        ? fieldText(record.unit) : undefined
      const state = readField({
        ...record, [name]: typed[fieldPointer([...path, name])] ?? value,
      }, name, { unit: fieldText(fieldRecord(value).unit) ?? unit, fallbackReason: scopeReason })
      const label = name === 'strength' || name === 'direction' ? labels[name]
        : name === 'skew_label' && (country === 'england' || country === 'france') ? displayedDistributionSkew(record)
          : undefined
      return [{
        key: [...path, name].join('.'), name, group: path.length ? path.join(' · ') : undefined,
        state: state.kind === 'value' && label !== undefined ? { ...state, value: label } : state,
      }]
    })
  }
  return collect(section.stats)
}

export function sectionField(section: SectionItem, name: string) {
  const typed = section.fields?.[fieldPointer([name])]
  return readField({ ...section.stats, [name]: typed ?? section.stats[name] }, name, {
    unit: fieldText(fieldRecord(section.stats[name]).unit),
    fallbackReason: evidenceReason(section.chart_data),
  })
}
