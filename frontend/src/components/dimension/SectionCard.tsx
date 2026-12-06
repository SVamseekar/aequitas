import { useState } from "react"
import { Info } from "lucide-react"
import type { SectionItem } from "@/api/types"
import { Markdown } from "@/components/shared/Markdown"
import { ChartRenderer } from "@/components/charts/ChartRenderer"
import { statLabel, sectionTitle } from "@/lib/constants"
import { formatConcentrationIndex, formatPalma } from "@/lib/metricsCanon"
import { extractHeadline } from "@/lib/narrative"
import { ProvenancePanel } from "./ProvenancePanel"
import { useFilters } from "@/api/hooks"
import { sectionField, sectionFields, sectionPresentation, sectionStatDisplayDigits } from '@/lib/sectionPresentation'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { evidenceReason, fieldRecord, fieldText, readField } from '@/components/fieldState/fieldState'
import { modelFeatureLabel } from '@/lib/modelLabels'
import { ChartInsights } from './ChartInsights'
import { chartMethod } from '@/lib/chartInsights'
import { formatMaxDigits, roundDisplay } from '@/lib/serviceData'
import { formatPearsonCoefficient, formatPearsonProbability, pearsonLabels } from '@/lib/pearsonPresentation'

function formatValue(key: string, v: unknown, country: string, unavailable = "—"): string {
  if (key === "palma" || key === "palma_ratio") return formatPalma(v)
  if (key === "concentration_index") return formatConcentrationIndex(v)
  if (key === "bcr") return typeof v === "number" && Number.isFinite(v) ? v.toFixed(2) : "Unavailable"
  if (v === null || v === undefined) return unavailable
  if (typeof v === "number") {
    if (!Number.isFinite(v)) return unavailable
    if (key === 'r2') return v.toFixed(country === 'england' ? 3 : 4)
    if (key === 'top_importance') return v.toFixed(4)
    if (key === 'p_value') return formatPearsonProbability(v, country)
    if (key === 'r') return formatPearsonCoefficient(v, country)
    if (key === "gini") return v.toFixed(4)
    if (country === "france" && key === "co2_value_k") {
      return `€${v.toLocaleString("en-GB", { maximumFractionDigits: 2 })}k / year`
    }
    if (v === 0) return key.includes("pct") ? "0.0%" : "0.0"
    if (key === "hhi" || key.includes("hhi")) return `${v.toLocaleString("en-GB", { maximumFractionDigits: 1 })} / 10,000`
    if (key === "top_operator_share") return `${v.toFixed(1)}%`
    if (key.includes("pct")) return `${v.toFixed(1)}%`
    if (key.includes("cost") || key.includes("benefit") || key.includes("value_k")) {
      if (country === "ireland") return `${v.toLocaleString(undefined, { maximumFractionDigits: 1 })} (people only)`
      return `£${v.toLocaleString(undefined, { maximumFractionDigits: 1 })}m`
    }
    if (key.includes("co2") || key.includes("saving")) return `${v.toLocaleString(undefined, { maximumFractionDigits: 0 })} t`
    if (Number.isInteger(v)) return v.toLocaleString()
    return parseFloat(v.toPrecision(4)).toString()
  }
  if (typeof v === "string") return key === 'top_feature' ? modelFeatureLabel(v) : v
  if (typeof v === "object" && !Array.isArray(v)) {
    const obj = v as Record<string, unknown>
    if ("best" in obj && "worst" in obj) {
      const best = obj.best as Record<string, unknown>
      const worst = obj.worst as Record<string, unknown>
      return `Best: ${best.name} (${best.value}) | Worst: ${worst.name} (${worst.value})`
    }
    if ("label" in obj && "value" in obj) return `${obj.label}: ${obj.value}`
    if ("name" in obj && "value" in obj) return `${obj.name}: ${obj.value}`
    if ("national_avg" in obj) return String(obj.national_avg)
    const entries = Object.entries(obj).filter(([, val]) => typeof val !== "object")
    if (entries.length > 0) return entries.map(([k, val]) => `${k}: ${val}`).join(", ")
    return JSON.stringify(v)
  }
  return String(v)
}

function formatKey(key: string, country: string): string {
  const labels: Record<string, string> = {
    r2: 'R²', rf_r2_test: 'Held-out R²', n: 'Paired observations', n_communes: 'Matched communes',
    source_year: 'Source year', resolution: 'Source resolution', n_features: 'Features',
    top_feature: 'Highest-importance feature', top_importance: 'Mean absolute SHAP value',
    total_annual_cost_m: 'Indicative annual cost', service_target: 'Service target',
    areas_below_target: 'Areas below target', association: 'Stored relationship',
    n_observed: 'Observations', n_evening_isolated: 'Areas without evening service',
    pct_evening_isolated: 'Share of areas without evening service',
    n_sunday_desert: 'Areas without Sunday service', n_sunday_deserts: 'Areas without Sunday service',
    pct_sunday_desert: 'Share of areas without Sunday service',
    pct_sunday_deserts: 'Share of areas without Sunday service',
  }
  if (labels[key]) return labels[key]
  return statLabel(key, country)
}

/** Section / stat keys that resolve on GET /api/provenance/{id}. */
const PROVENANCE_KEYS: Record<string, string> = {
  f1_gini: "gini_national",
  gini: "gini_national",
  palma: "palma_ratio",
  concentration_index: "concentration_index",
}

interface Props {
  section: SectionItem
  featured?: boolean
}

export function SectionCard({ section, featured = false }: Props) {
  const [provenanceMetric, setProvenanceMetric] = useState<string | null>(null)
  const provenanceId =
    PROVENANCE_KEYS[section.section_id] ??
    (typeof section.stats?.gini === "number" ? "gini_national" : null)

  const { country } = useFilters()
  const presentation = sectionPresentation(section, country)

  const rawTitle = section.chart_data?.title
  const storedTitle = fieldText(section.stats.title) ?? fieldText(rawTitle)
  const title = presentation.title
    ?? (country !== 'england' ? storedTitle : undefined)
    ?? sectionTitle(section.section_id, country)
    ?? storedTitle
    ?? section.section_id.replace(/_/g, " ")

  const omitted = Boolean(section.stats?.omit)
  let chartData = omitted ? undefined : presentation.chartData
  if(featured&&chartData?.type==='scatter_regression')chartData={...chartData,show_summary:false}
  const pctCovered = section.stats?.pct_covered
  if (
    !omitted && country !== "ireland" &&
    section.section_id === "a3_walking_distance" &&
    typeof pctCovered === "number" &&
    (!chartData?.type || !chartData?.data)
  ) {
    chartData = {
      type: "horizontal_bar",
      x_label: country === 'england' ? '% of LSOAs' : '% of population',
      data: [
        { label: country === 'england' ? 'Non-zero access score' : 'Within 400m of a stop', value: Number(pctCovered.toFixed(1)) },
        { label: country === 'england' ? 'Zero access score' : 'Beyond 400m', value: Number((100 - pctCovered).toFixed(1)) },
      ],
    }
  }

  const hasChart = Boolean(
    chartData &&
      (chartData.type || chartData.empty_reason || (Array.isArray(chartData.data) && chartData.data.length > 0)),
  )
  const narrative = chartMethod(section,country)
  const hasNarrative = !!narrative?.trim()
  const headline = hasNarrative ? extractHeadline(narrative) : null

  const settlementSummary = country === 'england' && (section.section_id === 'f5_rural_penalty' || section.section_id === 'a6_urban_rural_gap')
  const { strength, direction } = pearsonLabels(section.stats, country)
  const summaryStats: [string, unknown][] | null = country === 'england' && section.chart_data.type === 'scatter_regression' ? [
    ['r', section.stats.r], ['n', section.stats.n], ['p_value', section.stats.p_value], ['association', `${direction ?? 'Unavailable'} (${strength ?? 'strength unavailable'})`],
  ] : country === 'england' && section.section_id === 'a7_investment_gap' ? [
    ['areas_below_target', `${formatValue('pct_below', section.stats.pct_below, country)} · ${formatValue('n_below', section.stats.n_below, country)} areas`],
    ['service_target', `${formatValue('target', section.stats.target, country)} trips per capita (${section.stats.target_description ?? 'benchmark unavailable'})`],
    ['mean_gap', section.stats.mean_gap], ['total_annual_cost_m', section.stats.total_annual_cost_m],
  ] : settlementSummary ? [
    ['urban_value', section.stats.urban_value], ['rural_value', section.stats.rural_value], ['gap_pct', section.stats.gap_pct],
    ['observations', `Urban: ${typeof section.stats.n_urban === 'number' ? section.stats.n_urban.toLocaleString('en-GB') : '—'}\nRural: ${typeof section.stats.n_rural === 'number' ? section.stats.n_rural.toLocaleString('en-GB') : '—'}`],
  ] : null

  const fields = sectionFields(section, featured, country)
  const displayStats = summaryStats ? [
    ...summaryStats.map(([name, value]) => ({
      key: name, name, group: undefined,
      state: ['areas_below_target', 'service_target', 'observations', 'association'].includes(name)
        ? readField({ [name]: value }, name) : sectionField(section, name),
    })),
    ...fields.filter(field => field.state.kind !== 'value' && !summaryStats.some(([name]) => name === field.key)),
  ] : fields
  const rankingStats = Object.entries(section.stats).flatMap(([key, raw]) => {
    const value = fieldRecord(raw)
    return 'best' in value && 'worst' in value ? [{ key, value }] : []
  })
  const unavailableReason = evidenceReason(section.stats) ?? evidenceReason(section.chart_data)
    ?? (omitted || (!hasChart && !displayStats.length) ? 'The selected pack does not supply this exhibit.' : undefined)
  const hasRanking = rankingStats.length > 0
  const shownStats = hasRanking ? displayStats.filter(field => field.key !== 'national_avg' || field.state.kind === 'null') : displayStats
  const average = readField(section.stats, 'national_avg', { unit: fieldText(section.stats.unit) })
  const related = fieldRecord(chartData?.social_housing)

  return (
    <>
      <article data-section={section.section_id} className={`app-glass-strong rounded-2xl overflow-hidden mb-4 animate-fade-in${featured && hasChart ? ' evidence-featured' : ''}`}>
        {/* Header */}
        <div className="px-5 pt-4 pb-3 flex items-center justify-between">
          <h3 className="text-sm font-semibold tracking-tight text-foreground">{title}</h3>
          {provenanceId && (
            <button
              type="button"
              onClick={() => setProvenanceMetric(provenanceId)}
              className="text-muted-foreground hover:text-primary transition-colors ml-2"
              title="Show data source"
              aria-label="Show data provenance"
            >
              <Info className="w-3.5 h-3.5" />
            </button>
          )}
        </div>

        {/* Headline finding */}
        {headline && !(featured&&chartData?.type==='scatter_regression') && (
          <div className="px-5 pb-3">
            <p className="text-sm text-foreground border-l-2 border-primary pl-3 leading-relaxed">
              {featured && section.section_id === 'f1_gini' ? 'Lorenz curve: population ordered by trips per capita, lowest first.' : headline}
            </p>
          </div>
        )}

        {/* Chart */}
        {hasChart && (
          <div className="px-4 pb-3 evidence-chart">
            <ChartRenderer chartData={chartData ?? {}} />
          </div>
        )}

        {/* Ranking summary */}
        {hasRanking && (
          <div className="px-5 pb-3">
            {rankingStats.map(({ key, value }) => {
              const best = fieldRecord(value.best)
              const worst = fieldRecord(value.worst)
              const rankDigits = sectionStatDisplayDigits(section.section_id, 'value', country)
              const formatRank = rankDigits === undefined ? undefined : (val: unknown) =>
                typeof val === 'number' ? formatMaxDigits(val, rankDigits) : String(val)
              return (
                <dl key={key} className="flex flex-wrap gap-4 text-xs">
                  <div><dt>Best</dt><dd>{String(best.name ?? '')} <FieldValue state={readField(best, 'value', { fallbackReason: unavailableReason })} format={formatRank} /></dd></div>
                  <div><dt>Worst</dt><dd>{String(worst.name ?? '')} <FieldValue state={readField(worst, 'value', { fallbackReason: unavailableReason })} format={formatRank} /></dd></div>
                  {average.kind !== 'null' && <div><dt>Average</dt><dd><FieldValue state={average} format={formatRank} /></dd></div>}
                </dl>
              )
            })}
          </div>
        )}

        {!hasChart && unavailableReason && <p className="px-5 pb-3 text-sm">
          <FieldValue state={{ kind: shownStats.some(field => field.state.kind !== 'null') ? 'partial' : 'null', reason: unavailableReason }} />
        </p>}

        {(shownStats.length > 0 || featured) && (
          <div className="px-5 pb-4 evidence-statistics">
            <ChartInsights section={section} country={country} showFieldStates={false} />
            {shownStats.length > 0 && <dl className={`grid grid-cols-1 gap-2${featured && hasChart && !settlementSummary ? '' : ' sm:grid-cols-2 lg:grid-cols-4'}`}>
              {shownStats.map(({ key, name, group, state }) => (
                <div key={key} data-stat={key} className="app-glass rounded-xl p-3">
                  <dt className="text-[11px] text-foreground uppercase tracking-wide leading-tight">
                    {group && `${group.replaceAll('_', ' ')} · `}
                    {settlementSummary && name === 'urban_value' ? section.section_id === 'f5_rural_penalty' ? 'Urban SQI' : 'Urban trips per capita' : settlementSummary && name === 'rural_value' ? section.section_id === 'f5_rural_penalty' ? 'Rural SQI' : 'Rural trips per capita' : settlementSummary && name === 'gap_pct' ? 'Relative gap' : name === 'pct_covered' && country === 'england' ? 'LSOAs with non-zero access score' : name === 'n_lsoas' ? `Observations (${country === 'ireland' ? 'Small Areas' : country === 'netherlands' ? 'buurten' : country === 'france' ? 'IRIS' : 'LSOAs'})` : formatKey(name, country)}
                  </dt>
                  <dd className="text-sm font-semibold text-foreground mt-1 tabular-nums whitespace-pre-line [overflow-wrap:anywhere]">
                    <FieldValue state={state} format={value => {
                      if (name === 'r' || name === 'p_value') return formatValue(name, value, country)
                      const digits = sectionStatDisplayDigits(section.section_id, name, country)
                      const display = digits === undefined ? value : roundDisplay(value, digits) ?? value
                      if (state.unit && digits !== undefined && typeof display === 'number') {
                        return formatMaxDigits(display, digits)
                      }
                      return formatValue(state.unit ? '' : name, display, country)
                    }} />
                  </dd>
                </div>
              ))}
            </dl>}
          </div>
        )}

        {Object.keys(related).length > 0 && <div className="px-4 pb-3">
          <h4 className="text-sm font-semibold">Social housing relationship</h4>
          <ChartRenderer chartData={related} />
        </div>}

        {hasNarrative && (
          <div className="px-5 pb-4 border-t border-border/60 pt-3">
            {featured && section.section_id === 'f1_gini' && <p className='text-xs text-muted-foreground mb-3'>Gini, Palma and the deprivation concentration index describe distinct distributions. Income Gini is a separate measure and is not a direct benchmark for service inequality.</p>}
            <p className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground mb-2">
              What this shows
            </p>
            <div className="text-sm">
              <Markdown content={narrative} />
            </div>
          </div>
        )}
      </article>

      {provenanceMetric && (
        <ProvenancePanel
          metricId={provenanceMetric}
          onClose={() => setProvenanceMetric(null)}
        />
      )}
    </>
  )
}
