import type { SectionItem } from '@/api/types'
import { EvidenceDetails, EvidenceNotes, EvidenceSource, EvidenceTable, EvidenceValue } from '@/components/evidence/EvidenceBlocks'
import { evidenceNumber, evidenceText, missingEvidence } from '@/components/evidence/evidenceFields'
import { ScenarioPlot } from './ScenarioPlot'
import { hasScenarioMark } from './scenarioEvidenceFields'
import { ProcurementEvidence, ScenarioSources } from './ScenarioScreenEvidence'
import { comparisonData } from './scenarioComparisonData'

const metrics = [
  { key: 'population', label: 'Target population', unit: 'People' },
  { key: 'cost', label: 'Annual operating cost', unit: undefined },
  { key: 'carbon', label: 'CO₂ saved', unit: 'Tonnes/year' },
] as const

export function ScenarioComparison({ section, country, sources = [] }: { section: SectionItem; country: string; sources?: SectionItem[] }) {
  const { rows, annual, rankings, screen, stats, unit, reportedLowest, legacyLowestSupported } = comparisonData(section, country, sources)
  const conflicts = rows.filter(row => row.conflict)
  const hasScreenRows = rows.some(row => row.screenRow)
  const showBasis = hasScreenRows || rows.some(row => row.comparability || row.basis)
  const showBcr = rows.some(row => row.bcr)
  const showBenefit = rows.some(row => row.benefit)
  const showPriceYear = hasScreenRows || rows.some(row => row.priceYear.state !== 'null')
  const showOpeningYear = hasScreenRows || rows.some(row => row.openingYear.state !== 'null')
  const pricedRows = annual.filter(row => hasScenarioMark(row.cost))
  const annualUnits = new Set(pricedRows.map(row => row.costUnit))
  const priceYears = new Set(pricedRows.map(row => evidenceNumber(row.priceYear)))
  const openingYears = new Set(pricedRows.map(row => evidenceNumber(row.openingYear)))
  const costComparisonReasons = [
    ...(annualUnits.size > 1 ? ['The amounts use different units.'] : []),
    ...(priceYears.size > 1 ? [priceYears.has(undefined) ? 'A common price year is unavailable.' : 'The amounts use different price years.'] : []),
    ...(openingYears.size > 1 ? [openingYears.has(undefined) ? 'A common opening year is unavailable.' : 'The amounts use different opening years.'] : []),
    ...pricedRows.flatMap(({ name, comparability, comparabilityReason }) =>
      comparability && !(comparability.state === 'value' && comparability.value === true)
        ? [`${name} · ${comparabilityReason ?? ('reason' in comparability ? comparability.reason : 'The contract marks this amount as non-comparable.')}`] : []),
  ]
  const [costUnit] = annualUnits
  const [priceYear] = priceYears
  const costAxis = costUnit ?? unit ?? 'Annual operating cost'

  return <div className="scenario-comparison">
    <section className="app-panel">
      <h2>Scenario comparison</h2>
      <p>Target populations count people meeting each intervention’s targeting criteria.</p>
      {conflicts.length > 0 && <div role="alert" className="scenario-source-conflict">
        <h3>Source records disagree</h3>
        {conflicts.map(row => row.conflict && <p key={row.id}>{row.name} · comparison stores <EvidenceValue field={row.conflict.population} /> people.
          The {row.conflict.label} stores <EvidenceValue field={row.conflict.other} digits={1} /> people.</p>)}
      </div>}
      {rows.length ? <EvidenceTable name="Stored scenario comparison" columns={[
        'Scenario', 'Target population', 'Annual operating cost', ...(showPriceYear ? ['Price year'] : []),
        ...(showOpeningYear ? ['Opening year'] : []), 'CO₂ saved', ...(showBenefit ? ['Passenger time benefit'] : []),
        ...(showBcr ? ['Benefit–cost ratio'] : []), ...(showBasis ? ['Annual cost basis'] : []),
      ]}>
        {rows.map(row => <tr key={row.id}>
          <th scope="row">{row.name}</th>
          <td><EvidenceValue field={row.population} unit="people" /></td>
          <td><EvidenceValue field={row.cost} unit={row.costUnit} />
            <EvidenceSource label="Annual operating cost source" fallbackUrl={row.reviewedSource} />
            {row.supersededChange && <div>Procurement screen · <EvidenceValue field={row.supersededChange} /></div>}
          </td>
          {showPriceYear && <td><EvidenceValue field={row.priceYear} grouping={false} /></td>}
          {showOpeningYear && <td><EvidenceValue field={row.openingYear} grouping={false} /></td>}
          <td><EvidenceValue field={row.carbon} unit="tonnes/year" /></td>
          {showBenefit && <td><EvidenceValue field={row.benefit ?? missingEvidence()} unit={unit} /></td>}
          {showBcr && <td><EvidenceValue field={row.bcr ?? missingEvidence()} /></td>}
          {showBasis && <td>
            {row.basis && !row.procurement && <EvidenceValue field={row.basis} />}
            {row.comparability && !row.procurement && <div>Comparable: <EvidenceValue field={row.comparability} /></div>}
            {row.procurement && <span>Separate procurement evidence below</span>}
            {row.screenRow && !row.procurement && <EvidenceSource label="Row appraisal source"
              fallbackUrl={evidenceText(row.screenRow.read('appraisal_source'))} />}
          </td>}
        </tr>)}
      </EvidenceTable> : <p><EvidenceValue field={screen.has('value') ? screen.read('value') : stats.read('scenarios', 'rows')} /></p>}
    </section>
    {rows.length > 0 && <div className="scenario-comparison-plots">{metrics.map(metric => {
      const isCost = metric.key === 'cost'
      const plotRows = isCost ? annual : rows
      const axis = metric.unit ?? (priceYear === undefined ? costAxis : `${costAxis} (${priceYear} prices)`)
      const observations = plotRows.map(row => ({
        id: row.id, name: row.name, field: row[metric.key],
      }))
      return <section className="app-panel" key={metric.key}>
        <h2>{metric.label}</h2>
        {isCost && costComparisonReasons.length > 0 ? <>
          <p>Annual amounts are listed separately in the table.</p>
          <ul>{costComparisonReasons.map(reason => <li key={reason}>{reason}</li>)}</ul>
        </>
          : observations.some(row => hasScenarioMark(row.field)) ? <ScenarioPlot rows={observations}
            name={`Scenario ${metric.key === 'carbon' ? 'co2' : metric.key} comparison`} unit={axis} />
            : <p>No stored values for this measure.</p>}
      </section>
    })}</div>}
    {rows.flatMap(row => row.procurement ? [<ProcurementEvidence key={row.id} group={row.procurement} />] : [])}
    {rankings.length > 0 && <section className="app-panel my-3">
      <h2>Annual operating cost ranking</h2>
      <EvidenceTable name="Annual operating cost ranking" columns={['Scenario', 'Supported rank']}>
        {rankings.map(({ row, rank }) => <tr key={row.id}>
          <th scope="row">{row.name}</th><td><EvidenceValue field={rank} /></td>
        </tr>)}
      </EvidenceTable>
      {screen.has('lowest_annual_cost_eur') && <EvidenceDetails metrics={[
        { label: 'Lowest annual cost bounds', field: screen.read('lowest_annual_cost_eur'), unit },
      ]} />}
    </section>}
    {(legacyLowestSupported || stats.has('lowest_cost_per_person_reason') || hasScreenRows) && <section className="app-panel my-3">
      <h2>Comparison basis</h2>
      {legacyLowestSupported && <p>Lowest stored annual cost per person: <EvidenceValue field={reportedLowest} /></p>}
      {!legacyLowestSupported && stats.has('lowest_cost_per_person_reason') && <EvidenceValue field={stats.read('lowest_cost_per_person_reason')} />}
      <EvidenceNotes fields={screen.fields} legacy={screen.record} />
    </section>}
    <ScenarioSources group={screen} />
    <ScenarioSources group={stats} />
  </div>
}
