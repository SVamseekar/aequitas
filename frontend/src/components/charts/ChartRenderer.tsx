import { lazy, Suspense, Component, type ReactNode } from "react"
import { ChartDataDisclosure, DataTable } from "./DataTable"
import { chartTableData, plotObservation } from "./chartTableData"
import { FieldValue } from "@/components/fieldState/FieldValue"
import { fieldNumber, fieldRecord, fieldText, readField } from "@/components/fieldState/fieldState"

const HorizontalBarChart = lazy(() => import("./HorizontalBarChart"))
const ScatterRegressionChart = lazy(() => import("./ScatterRegressionChart"))
const LorenzCurveChart = lazy(() => import("./LorenzCurveChart"))
const ShapBarChart = lazy(() => import("./ShapBarChart"))
const ChoroplethMap = lazy(() => import("./ChoroplethMap"))
const HeatmapChart = lazy(() => import("./HeatmapChart"))
const BoxViolinChart = lazy(() => import("./BoxViolinChart"))
const ScatterClustersChart = lazy(() => import("./ScatterClustersChart"))
const KpiTiles = lazy(() => import("./KpiTiles"))
const GaugeChart = lazy(() => import("./GaugeChart"))

class ChartErrorBoundary extends Component<
  { children: ReactNode; chartData: Props['chartData'] },
  { hasError: boolean; chartData: Props['chartData'] }
> {
  state = { hasError: false, chartData: this.props.chartData }
  static getDerivedStateFromProps(props: Props, state: { chartData: Props['chartData'] }) {
    return props.chartData === state.chartData ? null : { hasError: false, chartData: props.chartData }
  }
  static getDerivedStateFromError() { return { hasError: true } }
  render() {
    if (this.state.hasError) {
      return <p className="text-sm py-4"><FieldValue status="error" reason="Chart could not be rendered." /></p>
    }
    return this.props.children
  }
}

interface Props {
  chartData: Record<string, unknown>
}

export function ChartRenderer({ chartData }: Props) {
  if (!chartData || Object.keys(chartData).length === 0) {
    return null
  }
  const emptyReason = fieldText(chartData.empty_reason)
  const type = chartData.type
  const fallback = <div className="h-64 bg-muted rounded p-3"><FieldValue status="loading" reason="Loading chart…" /></div>
  const hasClusterCounts = type === 'scatter_clusters' && chartData.show_counts !== false && Array.isArray(chartData.cluster_sizes) && chartData.cluster_sizes.length > 0
  const hasObservations = !emptyReason || hasClusterCounts || chartTableData(chartData).rows.some(row => {
    if (type === 'scatter_regression' || type === 'scatter_clusters') {
      return fieldNumber(plotObservation(row.x)) && fieldNumber(plotObservation(row.y))
    }
    if (type === 'kpi_tiles') return readField(row, 'value').kind !== 'null'
    if (type === 'heatmap' || type === 'horizontal_bar' || type === 'grouped_bar' || type === 'stacked_bar') {
      return fieldNumber(plotObservation(row.value))
    }
    return Object.values(row).some(value => fieldNumber(plotObservation(value)))
  })
  const empty = emptyReason && <p className="text-sm text-foreground py-3" data-testid="chart-honest-empty">
    <FieldValue state={{ kind: hasObservations ? 'partial' : 'null', reason: emptyReason }} />
  </p>

  const plotData = chartData.type === 'kpi_tiles' ? chartData : {
    ...chartData,
    value: plotObservation(chartData.value),
    ...Object.fromEntries(['data', 'features', 'groups', 'curve_points', 'markers'].flatMap(key => {
      const rows = chartData[key]
      return Array.isArray(rows) ? [[key, rows.map(row => Object.fromEntries(
        Object.entries(fieldRecord(row)).map(([field, value]) => [field, plotObservation(value)]),
      ))]] : []
    })),
    ...Object.fromEntries(['values', 'z'].flatMap(key => {
      const rows = chartData[key]
      return Array.isArray(rows) ? [[key, rows.map(row => Array.isArray(row) ? row.map(plotObservation) : row)]] : []
    })),
  }

  let chart: ReactNode
  switch (type) {
    case "histogram":
    case "ecdf":
    case "horizontal_bar":
    case "grouped_bar":
    case "stacked_bar":
      chart = <HorizontalBarChart chartData={plotData} />
      break
    case "scatter_regression":
      chart = <ScatterRegressionChart chartData={plotData} />
      break
    case "lorenz_curve":
      chart = <LorenzCurveChart chartData={plotData} />
      break
    case "shap_bar":
      chart = <ShapBarChart chartData={plotData} />
      break
    case "choropleth":
      chart = <ChoroplethMap chartData={plotData} />
      break
    case "heatmap":
      chart = <HeatmapChart chartData={plotData} />
      break
    case "box_violin":
      chart = <BoxViolinChart chartData={plotData} />
      break
    case "scatter_clusters":
      chart = <ScatterClustersChart chartData={plotData} />
      break
    case "kpi_tiles":
      chart = <KpiTiles chartData={plotData} />
      break
    case "gauge":
      chart = <GaugeChart chartData={plotData} />
      break
    default:
      if (emptyReason && !chartTableData(chartData).rows.length) return empty
      return <>{empty}<DataTable chartData={chartData} /></>
  }

  return (
    <>
      {empty}
      {hasObservations && <ChartErrorBoundary chartData={chartData}>
        <div className="chart-animate-in">
          <Suspense fallback={fallback}>{chart}</Suspense>
        </div>
      </ChartErrorBoundary>}
      {(type !== 'scatter_clusters' || (Array.isArray(chartData.data) && chartData.data.length > 0 && !chartData.scatter_suppressed)) &&
        (!emptyReason || chartTableData(chartData).rows.length > 0) &&
        <ChartDataDisclosure chartData={chartData} />}
    </>
  )
}
