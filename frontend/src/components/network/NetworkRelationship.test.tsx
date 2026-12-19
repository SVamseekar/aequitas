import { render, screen, within } from '@testing-library/react'
import { expect, it } from 'vitest'
import { NetworkRelationship } from './NetworkRelationship'

it('classifies the route relationship using the displayed England coefficient', () => {
  render(<NetworkRelationship section={{
    section_id: 'c5_length_vs_frequency', dimension: 'route_network', narrative: '', suppressed: false,
    stats: { r: 0.2996, strength: 'negligible', direction: 'positive' }, chart_data: {},
  }} />)
  const panel = screen.getByRole('heading', { name: 'Correlation (r)' }).parentElement!
  expect.soft(within(panel).queryByText('0.300')).toBeVisible()
  expect(within(panel).getByText('weak positive relationship')).toBeVisible()
})
