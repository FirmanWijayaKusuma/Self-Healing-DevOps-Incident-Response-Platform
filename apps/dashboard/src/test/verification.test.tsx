import { act, screen, within } from '@testing-library/react'
import { HttpResponse, http } from 'msw'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { RemediationExecution, RemediationVerification, VerificationStatus } from '../api/types'
import { VERIFICATION_POLL_MS } from '../pages/IncidentDetailPage'
import { renderApp } from './render'
import { API, AUDIT, INCIDENT_ID, PROPOSAL_ID, VIEWER_TOKEN, problem, proposal, server } from './server'

function verification(status: VerificationStatus): RemediationVerification {
  const decided = status === 'RECOVERED' || status === 'NOT_RECOVERED'
  return { status, checkedAt: decided ? '2026-12-15T10:07:00Z' : null, details: {} }
}

function execution(result: RemediationVerification | null): RemediationExecution {
  return {
    id: '66666666-6666-4666-8666-666666666666',
    proposalId: PROPOSAL_ID,
    eventId: '77777777-7777-4777-8777-777777777777',
    status: 'SUCCEEDED',
    executor: 'http-restart-v1',
    result: { restarted: true, downtimeMs: 1800 },
    error: null,
    startedAt: '2026-12-15T10:05:00Z',
    finishedAt: '2026-12-15T10:05:03Z',
    createdAt: '2026-12-15T10:05:00Z',
    updatedAt: '2026-12-15T10:05:03Z',
    verification: result,
  }
}

/** An approved and executed restart; each request for the execution takes the next answer, the last one repeats. */
function executedRestart(...answers: (RemediationVerification | null | 'error')[]) {
  const requests = { execution: 0, auditLog: 0 }
  server.use(
    http.get(`${API}/incidents/:id/remediations`, () =>
      HttpResponse.json([proposal({ actionType: 'RESTART_SERVICE', status: 'APPROVED', decidedBy: 'alice' })]),
    ),
    http.get(`${API}/incidents/:id/audit-log`, () => {
      requests.auditLog++
      return HttpResponse.json(AUDIT)
    }),
    http.get(`${API}/remediations/:id/execution`, () => {
      const answer = answers[Math.min(requests.execution++, answers.length - 1)] ?? null
      return answer === 'error' ? problem(503, 'Unavailable', 'try later') : HttpResponse.json(execution(answer))
    }),
  )
  renderApp({ token: VIEWER_TOKEN, path: `/incidents/${INCIDENT_ID}` })
  return requests
}

const badge = async () => within(await screen.findByLabelText('Recovery verification'))

const nextPoll = () => act(() => vi.advanceTimersByTimeAsync(VERIFICATION_POLL_MS))

describe('recovery verification', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it.each([
    ['RECOVERED', 'green', /the alert resolved after the restart · checked/],
    ['NOT_RECOVERED', 'red', /the alert did not resolve in time; escalate · checked/],
    ['NOT_APPLICABLE', 'gray', /no alert to verify against/],
  ] as const)('shows %s and does not poll', async (status, tone, text) => {
    const requests = executedRestart(verification(status))

    const shown = await badge()
    expect(shown.getByText(status)).toHaveClass(`badge-${tone}`)
    expect(shown.getByText(text)).toBeInTheDocument()

    await nextPoll()
    expect(requests.execution).toBe(1)
  })

  it.each(['RECOVERED', 'NOT_RECOVERED'] as const)('polls a PENDING verification until it is %s', async (final) => {
    const requests = executedRestart(verification('PENDING'), verification('PENDING'), 'error', verification(final))

    expect((await badge()).getByText('PENDING')).toHaveClass('badge-blue')
    await nextPoll() // still PENDING
    await nextPoll() // an error does not stop the polling
    expect((await badge()).getByText('PENDING')).toBeInTheDocument()
    expect(requests.auditLog).toBe(1)

    await nextPoll()
    expect(await screen.findByText(final)).toBeInTheDocument()
    await vi.waitFor(() => {
      expect(requests.auditLog).toBe(2) // the page reloads once: the audit log has a new entry
    })

    const total = requests.execution
    await nextPoll()
    await nextPoll()
    expect(requests.execution).toBe(total)
  })

  it('shows nothing for an execution without verification', async () => {
    executedRestart(null)
    await screen.findByText(/"restarted": true/)
    expect(screen.queryByLabelText('Recovery verification')).not.toBeInTheDocument()
  })
})
