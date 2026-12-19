import { Link, useSearchParams } from "react-router"
import { useFilters } from "@/api/hooks"
import { appPath, dimensionSlugFromApiRoute, withSearch } from "@/lib/appRoutes"
import {
  Scale,
  MapPin,
  Bus,
  Network,
  BarChart3,
  Euro,
  PoundSterling,
  FileText,
  Sliders,
  type LucideIcon,
} from "lucide-react"
import type { DimensionOverview } from "@/api/types"
import { SEVERITY } from "@/lib/colours"
import { EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField } from '@/components/evidence/evidenceFields'
import { formatHeadline } from "./formatHeadline"

const DIMENSION_ICONS: Record<string, LucideIcon> = {
  equity: Scale,
  accessibility: MapPin,
  service_quality: Bus,
  route_network: Network,
  correlations: BarChart3,
  economic: PoundSterling,
  bus_services_act: FileText,
  scenarios: Sliders,
}

interface Props {
  dim: DimensionOverview
}

export function DimensionCard({ dim }: Props) {
  const { country } = useFilters()
  const [params] = useSearchParams()
  const Icon =
    dim.id === "economic" &&
    (country === "ireland" || country === "netherlands" || country === "france")
      ? Euro
      : (DIMENSION_ICONS[dim.id] ?? Scale)
  const severityColor =
    dim.headline_stat.severity in SEVERITY
      ? SEVERITY[dim.headline_stat.severity as keyof typeof SEVERITY]
      : SEVERITY.low

  return (
    <Link
      to={withSearch(appPath(country, dimensionSlugFromApiRoute(dim.route)), params.toString())}
      className="app-glass-strong group block text-left p-5 rounded-2xl hover:border-primary/30 transition-all duration-200 hover:-translate-y-0.5"
    >
      <h3 className="flex items-center gap-2 text-sm font-semibold text-foreground group-hover:text-primary transition-colors">
        <Icon className="w-4 h-4 text-primary shrink-0" />
        {dim.name}
      </h3>
      <p className="text-2xl font-bold tabular-nums mt-2" style={{ color: severityColor }}>
        <EvidenceValue field={evidenceField(undefined, 'value', {
          value: dim.headline_stat.value == null || !Number.isFinite(dim.headline_stat.value) ? null : formatHeadline(dim, country),
        }, 'The selected scope does not supply this headline measure.')} />
      </p>
      <p className="text-sm text-muted-foreground mt-1 leading-snug">{dim.headline_stat.label}</p>
    </Link>
  )
}
