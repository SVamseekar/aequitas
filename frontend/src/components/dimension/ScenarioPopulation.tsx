import { CoverageProportion } from '@/components/access/CoverageProportion'
import { EvidenceTable, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceHasValue, evidenceNumber } from '@/components/evidence/evidenceFields'
import type { populationEvidence } from './scenarioEvidenceFields'

export function ScenarioPopulation({ population, country }: {
  population: ReturnType<typeof populationEvidence>; country: string
}) {
  const { rows, label, reason } = population
  // A share requires both exhaustive components from one cohort.
  const [affected, remaining] = rows.map(({ field }) => field.state === 'value' ? evidenceNumber(field) : undefined)
  const share = rows.length === 2 && affected !== undefined && remaining !== undefined &&
    affected >= 0 && remaining >= 0 && affected + remaining > 0 ? 100 * (affected / (affected + remaining)) : undefined
  return <section className="app-panel scenario-population scenario-population-impact">
    <h2>Population in the model cohort</h2>
    {label && <p>{label}</p>}
    {share !== undefined && <CoverageProportion country={country} covered={share}
      labels={[rows[0].name, rows[1].name]} colors={['#a84c29', '#565d63']} />}
    {rows.length ? <EvidenceTable name="Paired population" columns={['Group', 'People', ...(share !== undefined ? ['Share'] : [])]}>
      {rows.map(row => <tr key={row.index}><th scope="row">{row.name}</th>
        <td><EvidenceValue field={row.field} unit="people" /></td>
        {share !== undefined && <td>{(row.index === rows[0].index ? share : 100 - share).toFixed(1)}%</td>}
      </tr>)}
    </EvidenceTable> : <p><EvidenceValue field={{ state: 'null', value: null, reason }} /></p>}
    {rows.some(row => evidenceHasValue(row.field)) && share === undefined && <p>The share requires a complete paired population with a positive total.</p>}
  </section>
}
