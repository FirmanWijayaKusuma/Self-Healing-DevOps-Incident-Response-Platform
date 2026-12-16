import { screen, within } from '@testing-library/react'
import { HttpResponse, http } from 'msw'
import { describe, expect, it } from 'vitest'
import type { InvestigationEvidence } from '../api/types'
import { renderApp } from './render'
import { API, INCIDENT_ID, VIEWER_TOKEN, investigation, problem, server } from './server'

const EVIDENCE: InvestigationEvidence = {
  source: 'prometheus',
  window: { from: '2026-12-15T09:01:30Z', to: '2026-12-15T09:16:30Z', stepSeconds: 30, incidentAgeSeconds: 12 },
  metrics: [
    { name: 'request_rate', unit: 'requests/s', now: 4.98, min: 4.9, max: 5.05, last: 4.98 },
    { name: 'error_ratio', unit: 'ratio', now: 0.5234, min: 0, max: 0.54, last: 0.5234 },
    { name: 'p95_latency', unit: 'seconds', now: null, min: 0.0095, max: 1.469, last: 0.0095 },
  ],
  topErrorTypes: [
    { errorType: 'db_timeout', ratePerSecond: 2.31 },
    { errorType: 'internal_bug', ratePerSecond: 0.04 },
  ],
}

function show(evidence: InvestigationEvidence | null | undefined) {
  // undefined: the field is missing, as from a core-api older than V11.
  const body = evidence === undefined ? investigation() : investigation({ evidence })
  server.use(http.get(`${API}/incidents/:id/investigation`, () => HttpResponse.json(body)))
  return renderApp({ token: VIEWER_TOKEN, path: `/incidents/${INCIDENT_ID}` })
}

const section = async () => within(await screen.findByRole('region', { name: 'Evidence' }))

describe('evidence', () => {
  it('shows the metrics with their units and the top error types in order', async () => {
    show(EVIDENCE)

    const evidence = await section()
    const rows = within(evidence.getByRole('table', { name: 'Metrics' })).getAllByRole('row')
    expect(rows.map((row) => Array.from((row as HTMLTableRowElement).cells, (cell) => cell.textContent))).toEqual([
      ['Metric', 'Now', 'Min', 'Max', 'Last'],
      ['Request rate', '4.98 requests/s', '4.9 requests/s', '5.05 requests/s', '4.98 requests/s'],
      ['Error ratio', '52.34 %', '0 %', '54 %', '52.34 %'],
      ['p95 latency', '–', '0.0095 s', '1.469 s', '0.0095 s'],
    ])
    const errors = within(evidence.getByRole('list', { name: 'Top error types' })).getAllByRole('listitem')
    expect(errors.map((item) => item.textContent)).toEqual(['db_timeout 2.31 errors/s', 'internal_bug 0.04 errors/s'])
  })

  it('renders names from Prometheus as plain text', async () => {
    const html = '<img src=x onerror="window.hacked=1">'
    const { container } = show({
      ...EVIDENCE,
      metrics: [{ name: html, unit: '<b>u</b>', now: 1, min: 1, max: 1, last: 1 }],
      topErrorTypes: [{ errorType: html, ratePerSecond: 1 }],
    })

    const evidence = await section()
    expect(evidence.getAllByText(html)).toHaveLength(2)
    expect(evidence.getAllByText('1 <b>u</b>')).toHaveLength(4)
    expect(container.querySelector('img, b')).toBeNull()
  })

  it('says so when there were no errors', async () => {
    show({ ...EVIDENCE, topErrorTypes: [] })
    expect((await section()).getByText(/No errors in the last 5 minutes/)).toBeInTheDocument()
  })

  it.each([null, undefined])('says so when the investigation has no evidence (%s)', async (missing) => {
    show(missing)

    const evidence = await section()
    expect(evidence.getByText('No metrics were sent with this investigation.')).toBeInTheDocument()
    expect(evidence.queryByRole('table')).not.toBeInTheDocument()
  })

  it('is not shown while there is no investigation', async () => {
    server.use(
      http.get(`${API}/incidents/:id/investigation`, () => problem(404, 'Investigation not found', 'none yet')),
    )
    renderApp({ token: VIEWER_TOKEN, path: `/incidents/${INCIDENT_ID}` })

    expect(await screen.findByText(/No investigation stored yet/)).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Evidence' })).not.toBeInTheDocument()
  })
})
