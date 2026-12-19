import { describe, expect, it } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import type { SectionItem } from '@/api/types'
import { OnDemandRoutes } from '../OnDemandRoutes'

const section = (stats: Record<string, unknown>): SectionItem => ({
  section_id: 'b4_route_frequency', dimension: 'service_quality', suppressed: false, stats, chart_data: {}, narrative: '',
})

describe.each(['france', 'netherlands', 'ireland', 'england'])('On-demand route list (%s)', country => {
  const route = { route_id: `${country}:r1`, route_short_name: 'TAD 1', reason: 'on_demand_service' }

  it('lists each route with its reason', () => {
    render(<OnDemandRoutes section={section({ on_demand_routes: [route] })} />)
    expect(screen.getByRole('heading', { name: 'On-demand routes (1)' })).toBeInTheDocument()
    const row = within(screen.getByRole('table', { name: 'On-demand routes (1)' })).getByRole('row', { name: /TAD 1/ })
    expect(row).toHaveTextContent(`${country}:r1`)
    expect(row).toHaveTextContent('runs only when booked')
  })
})

describe('On-demand route list states', () => {
  it('states an empty list', () => {
    render(<OnDemandRoutes section={section({ on_demand_routes: [] })} />)
    expect(screen.getByText('No on-demand routes in this scope.')).toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })
  it('gives the reason when the list is null', () => {
    render(<OnDemandRoutes section={section({ on_demand_routes: null, unavailable: { on_demand_routes: 'No booking rules in this feed.' } })} />)
    expect(screen.getByText(/No booking rules in this feed\./)).toBeInTheDocument()
  })
  it('renders nothing for a section without the field', () => {
    const { container } = render(<OnDemandRoutes section={section({ n_routes: 4 })} />)
    expect(container).toBeEmptyDOMElement()
  })
})
