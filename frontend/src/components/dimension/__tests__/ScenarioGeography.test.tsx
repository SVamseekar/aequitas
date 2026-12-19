import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router'
import type { SectionItem } from '@/api/types'
import { PublicExhibitDetails } from '@/components/briefing/PublicExhibitDetails'
import { sectionTitle } from '@/lib/constants'
import { ScenarioOverview } from '../ScenarioOverview'

vi.mock('@/components/shared/SelectedRegionsMap', () => ({ default: () => <div>Selected geographic boundary</div> }))

const section = (geography?: string): SectionItem => ({
  section_id: 'ps4_franchise', dimension: 'scenarios', suppressed: false, chart_data: {}, narrative: '',
  stats: { scenario: { population_affected: 8772991, ...(geography ? { population_geography: geography } : {}) } },
})

describe.each(['france', 'netherlands', 'ireland', 'england'])('Scenario population geography (%s)', country => {
  const workspace = (geography?: string) => <MemoryRouter initialEntries={[`/app/${country}/scenarios?region=x`]}>
    <Routes><Route path="/app/:country/scenarios" element={<ScenarioOverview section={section(geography)} />} /></Routes>
  </MemoryRouter>

  it('labels a national population in the workspace and the public briefing', () => {
    const view = render(workspace('national'))
    expect(screen.getByRole('heading', { name: 'Target population (national)' })).toBeInTheDocument()
    view.unmount()
    render(<PublicExhibitDetails section={section('national')} country={country} />)
    expect(screen.getByText('Target population (national)')).toBeInTheDocument()
  })

  it('keeps the plain label for a filtered population', () => {
    render(workspace())
    expect(screen.getByRole('heading', { name: 'Target population' })).toBeInTheDocument()
  })
})

describe('France a7 title', () => {
  it('names the service gap that the chart plots', () => {
    expect(sectionTitle('a7_investment_gap', 'france')).toBe('Gap to national median weekday service')
  })
})
