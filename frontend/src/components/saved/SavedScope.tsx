import { AREA_TYPES } from '@/lib/constants'
import { savedContextLabels } from '@/lib/workspace'
import { EvidenceDetails, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceField } from '@/components/evidence/evidenceFields'

export function SavedScopeValue({ value, label }: { value?: string | null; label: string }) {
  return <EvidenceValue field={evidenceField(undefined, 'value', { value }, `${label} was not stored with this record.`)} />
}

export function SavedScope({ context }: { context: unknown }) {
  const { context: saved, country, region, network } = savedContextLabels(context)
  const area = saved?.query.urban_rural
  const mode = saved?.query.mode
  const values = [
    ['Country', saved && country], ['Region', saved?.query.region ? region : null],
    ['Area', AREA_TYPES.find(item => item.code === area)?.name ?? area],
    ['Network date', saved?.query.pack || saved?.query.as_of ? network : null],
    ['Network mode', mode === 'all' ? 'All public transport' : mode === 'bus' ? 'Bus' : null],
  ] as const
  return <EvidenceDetails metrics={values.map(([label, value]) => ({
    label, field: evidenceField(undefined, 'value', { value }, `${label} was not stored with this record.`),
  }))} />
}
