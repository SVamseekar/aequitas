import { appPath } from '@/lib/appRoutes'
import { DIMENSION_API_IDS, regionsForCountry, type CountryCode } from '@/lib/constants'
import { EVIDENCE_VIEWS } from '@/lib/evidenceViews'
import { canonicalExhibitId } from '@/lib/uniqueExhibits'

export function briefingScope(params: URLSearchParams) {
  const area = params.get('urban_rural')
  return {
    region: params.get('region') || 'all',
    urbanRural: area === 'urban' || area === 'rural' ? area : 'all',
    pack: params.get('pack') ?? params.get('as_of') ?? '',
    mode: params.get('mode')?.toLowerCase() === 'all' ? 'all' : 'bus',
  } as const
}

export function briefingCountrySearch(params: URLSearchParams, country: CountryCode) {
  const next = new URLSearchParams(params)
  if (next.get('country') !== country) {
    next.delete('exhibit')
    const region = next.get('region')
    if (region && !regionsForCountry(country).some(row => row.code === region)) next.set('region', 'all')
  }
  next.set('country', country)
  return next
}

export function currentNetworkSearch(params: URLSearchParams) {
  const next = new URLSearchParams(params)
  next.delete('pack')
  next.delete('as_of')
  return next.size ? `?${next}` : ''
}

export function briefingWorkspaceLink(country: CountryCode, params: URLSearchParams, slug = '') {
  const pages: Record<string, string> = { appraisal: 'economy', destinations: 'access', realtime: 'ops', chat: '' }
  const page = pages[slug] ?? slug
  const next = new URLSearchParams()
  const { region, urbanRural, pack, mode } = briefingScope(params)
  next.set('region', region)
  next.set('urban_rural', urbanRural)
  if (pack) next.set('pack', pack)
  next.set('mode', mode)
  const dimension = DIMENSION_API_IDS[page]
  const exhibit = dimension && canonicalExhibitId(dimension, params.get('exhibit'))
  if (exhibit) {
    next.set('exhibit', exhibit)
    const view = EVIDENCE_VIEWS[dimension]?.find(row => row.sections.includes(exhibit))
    if (view) next.set('view', view.id)
  }
  if (page === 'reach') next.set('view', 'travel-time')
  if (slug === 'destinations') next.set('view', 'destinations')
  for (const key of page === 'reach' ? ['dest', 'cutoff'] : page === 'time' ? ['metric'] : []) {
    const value = params.get(key)
    if (value) next.set(key, value)
  }
  return { pathname: appPath(country, page), search: `?${next}` }
}
