import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { EvidenceNotes } from '@/components/evidence/EvidenceBlocks'
import { FieldValue } from '../FieldValue'

const countries = ['England', 'Netherlands', 'Ireland', 'France']

describe.each(countries)('%s long null reasons', country => {
  const first = `AOM 1 in ${country} has no outturn for St. Brieuc.`
  const long = [first, 'AOM 2 has no outturn.', 'AOM 3 has no outturn.', 'AOM 4 has no outturn.'].join(' ')

  it('shows the first sentence and a toggle that is valid inside a paragraph', () => {
    const { container } = render(<p><FieldValue state={{ kind: 'null', reason: long }} /></p>)
    const toggle = screen.getByRole('button', { name: /\+3 more reasons/ })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(toggle).toHaveTextContent('show the full explanation')
    expect(container.querySelector('span.print\\:hidden')).toHaveTextContent(first)
    expect(container.querySelector('p div, p details, p section')).toBeNull()
    fireEvent.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(document.getElementById(toggle.getAttribute('aria-controls')!)?.textContent).toBe(long)
    expect(container.querySelector('.print\\:inline')?.textContent).toBe(long)
  })

  it('leaves short reasons and single sentences in full', () => {
    const sentence = `No ${country} source `.repeat(30).trim() + '.'
    render(<>
      <FieldValue state={{ kind: 'null', reason: 'One. Two. Three.' }} />
      <FieldValue state={{ kind: 'partial', reason: sentence }} />
    </>)
    expect(screen.getByText('One. Two. Three.')).toBeVisible()
    expect(screen.getByText(sentence)).toBeVisible()
    expect(screen.queryByRole('button')).toBeNull()
  })
})

it('collapses a long evidence note reason', () => {
  render(<EvidenceNotes legacy={{ reason: 'A is missing. B is missing. C is missing. D is missing.' }} />)
  expect(screen.getByText('+3 more reasons')).toBeInTheDocument()
})
