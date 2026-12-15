import { screen, within } from '@testing-library/react'
import { HttpResponse, http } from 'msw'
import { describe, expect, it } from 'vitest'
import type { RemediationExecution } from '../api/types'
import { renderApp } from './render'
import {
  API,
  APPROVER_TOKEN,
  HIGH_PROPOSAL_ID,
  PROPOSAL_ID,
  VIEWER_TOKEN,
  problem,
  proposal,
  server,
} from './server'

const DETAIL = '/incidents/11111111-1111-4111-8111-111111111111'

interface Sent {
  path: string
  body: unknown
}

function recordDecisions(response: () => Response = () => HttpResponse.json(proposal({ status: 'APPROVED' }))) {
  const sent: Sent[] = []
  const record = async ({ request }: { request: Request }) => {
    sent.push({ path: new URL(request.url).pathname, body: await request.json() })
    return response()
  }
  server.use(http.post(`${API}/remediations/:id/approve`, record), http.post(`${API}/remediations/:id/reject`, record))
  return sent
}

async function card(name: string) {
  return within(await screen.findByLabelText(`Proposal ${name}`))
}

describe('approve / reject', () => {
  it('is not offered to a VIEWER', async () => {
    renderApp({ token: VIEWER_TOKEN, path: DETAIL })

    await screen.findByLabelText('Proposal SCALE_UP')
    expect(screen.queryByRole('button', { name: /Approve/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Reject/ })).not.toBeInTheDocument()
  })

  it('is offered to an APPROVER, only after a confirmation step', async () => {
    const sent = recordDecisions()
    const { user } = renderApp({ token: APPROVER_TOKEN, path: DETAIL })

    const scaleUp = await card('SCALE_UP')
    await user.click(scaleUp.getByRole('button', { name: 'Approve…' }))
    expect(sent).toHaveLength(0)
    expect(scaleUp.getByLabelText('Reason (optional)')).toHaveFocus()
    await user.click(scaleUp.getByRole('button', { name: 'Cancel' }))
    expect(sent).toHaveLength(0)
    expect(scaleUp.getByRole('button', { name: 'Approve…' })).toBeInTheDocument()
  })

  it('requires a reason to reject', async () => {
    const sent = recordDecisions(() => HttpResponse.json(proposal({ status: 'REJECTED' })))
    const { user } = renderApp({ token: APPROVER_TOKEN, path: DETAIL })

    const scaleUp = await card('SCALE_UP')
    await user.click(scaleUp.getByRole('button', { name: 'Reject…' }))
    await user.click(scaleUp.getByRole('button', { name: 'Confirm rejection' }))

    expect(scaleUp.getByRole('alert')).toHaveTextContent('A reason is required to reject a proposal.')
    expect(sent).toHaveLength(0)

    await user.type(scaleUp.getByLabelText('Reason (required)'), '  wrong service  ')
    await user.click(scaleUp.getByRole('button', { name: 'Confirm rejection' }))

    expect(await screen.findByText('Rejected.')).toBeInTheDocument()
    expect(sent).toEqual([{ path: `/api/v1/remediations/${PROPOSAL_ID}/reject`, body: { reason: 'wrong service' } }])
  })

  it('requires a reason to approve a HIGH-risk action but not a MEDIUM one', async () => {
    const sent = recordDecisions()
    const { user } = renderApp({ token: APPROVER_TOKEN, path: DETAIL })

    const rollback = await card('ROLLBACK_DEPLOYMENT')
    await user.click(rollback.getByRole('button', { name: 'Approve…' }))
    await user.click(rollback.getByRole('button', { name: 'Confirm approval' }))
    expect(rollback.getByRole('alert')).toHaveTextContent('A reason is required to approve a HIGH-risk action.')
    expect(sent).toHaveLength(0)

    const scaleUp = await card('SCALE_UP')
    await user.click(scaleUp.getByRole('button', { name: 'Approve…' }))
    await user.click(scaleUp.getByRole('button', { name: 'Confirm approval' }))
    await screen.findByText(/Approved/)
    expect(sent).toEqual([{ path: `/api/v1/remediations/${PROPOSAL_ID}/approve`, body: {} }])
  })

  it('sends the reason of a HIGH-risk approval', async () => {
    const sent = recordDecisions(() =>
      HttpResponse.json(proposal({ id: HIGH_PROPOSAL_ID, status: 'APPROVED', riskLevel: 'HIGH' })),
    )
    const { user } = renderApp({ token: APPROVER_TOKEN, path: DETAIL })

    const rollback = await card('ROLLBACK_DEPLOYMENT')
    await user.click(rollback.getByRole('button', { name: 'Approve…' }))
    await user.type(rollback.getByLabelText('Reason (required)'), 'errors started with the deploy')
    await user.click(rollback.getByRole('button', { name: 'Confirm approval' }))

    await screen.findByText(/Approved/)
    expect(sent).toEqual([
      { path: `/api/v1/remediations/${HIGH_PROPOSAL_ID}/approve`, body: { reason: 'errors started with the deploy' } },
    ])
  })

  it('explains a 409 clearly', async () => {
    recordDecisions(() =>
      problem(409, 'Remediation proposal already decided', `Remediation proposal ${PROPOSAL_ID} is already APPROVED`),
    )
    const { user } = renderApp({ token: APPROVER_TOKEN, path: DETAIL })

    const scaleUp = await card('SCALE_UP')
    await user.click(scaleUp.getByRole('button', { name: 'Approve…' }))
    await user.click(scaleUp.getByRole('button', { name: 'Confirm approval' }))

    expect(await scaleUp.findByRole('status')).toHaveTextContent(
      `This proposal can no longer be decided: Remediation proposal ${PROPOSAL_ID} is already APPROVED. The page shows its current state.`,
    )
  })

  it('explains a 403 and a 400', async () => {
    recordDecisions(() => problem(403, 'Forbidden', 'The role of this API token does not allow this request'))
    const { user } = renderApp({ token: APPROVER_TOKEN, path: DETAIL })

    const scaleUp = await card('SCALE_UP')
    await user.click(scaleUp.getByRole('button', { name: 'Approve…' }))
    await user.click(scaleUp.getByRole('button', { name: 'Confirm approval' }))
    expect(await scaleUp.findByRole('alert')).toHaveTextContent('Your role does not allow this action.')

    recordDecisions(() => problem(400, 'Reason required', 'A reason is required to approve a HIGH-risk action'))
    await user.click(scaleUp.getByRole('button', { name: 'Confirm approval' }))
    expect(await scaleUp.findByRole('alert')).toHaveTextContent(
      'The request was rejected: A reason is required to approve a HIGH-risk action.',
    )
  })

  it('polls the execution after an approval until it has finished', async () => {
    recordDecisions()
    let approved = false
    let polls = 0
    const execution: RemediationExecution = {
      id: '66666666-6666-4666-8666-666666666666',
      proposalId: PROPOSAL_ID,
      eventId: '77777777-7777-4777-8777-777777777777',
      status: 'SUCCEEDED',
      executor: 'simulated-v1',
      result: { simulated: true, replicas: 3 },
      error: null,
      startedAt: '2026-12-14T10:05:00Z',
      finishedAt: '2026-12-14T10:05:01Z',
      createdAt: '2026-12-14T10:05:00Z',
      updatedAt: '2026-12-14T10:05:01Z',
      verification: null,
    }
    server.use(
      http.post(`${API}/remediations/:id/approve`, () => {
        approved = true
        return HttpResponse.json(proposal({ status: 'APPROVED', decidedBy: 'alice', decidedAt: '2026-12-14T10:05:00Z' }))
      }),
      http.get(`${API}/incidents/:id/remediations`, () =>
        HttpResponse.json([
          approved
            ? proposal({ status: 'APPROVED', decidedBy: 'alice', decidedAt: '2026-12-14T10:05:00Z' })
            : proposal(),
        ]),
      ),
      http.get(`${API}/remediations/:id/execution`, () => {
        polls++
        return HttpResponse.json(execution)
      }),
    )
    const { user } = renderApp({ token: APPROVER_TOKEN, path: DETAIL })

    const scaleUp = await card('SCALE_UP')
    await user.click(scaleUp.getByRole('button', { name: 'Approve…' }))
    await user.click(scaleUp.getByRole('button', { name: 'Confirm approval' }))

    const updated = await card('SCALE_UP')
    expect(await updated.findByText('SUCCEEDED')).toBeInTheDocument()
    expect(updated.getByText(/"simulated": true/)).toBeInTheDocument()
    expect(polls).toBeGreaterThan(0)
    expect(updated.queryByLabelText('Recovery verification')).not.toBeInTheDocument()
    expect(updated.queryByRole('button', { name: 'Approve…' })).not.toBeInTheDocument()
  })

  it.each([
    ['SUCCEEDED', 'RECOVERED'],
    ['FAILED', null],
  ] as const)('removes the waiting banner once the execution has %s', async (status, verified) => {
    let approved = false
    let finish = () => {}
    const finished = new Promise<void>((resolve) => {
      finish = resolve
    })
    const decided = proposal({ status: 'APPROVED', decidedBy: 'alice', decidedAt: '2026-12-14T10:05:00Z' })
    const execution: RemediationExecution = {
      id: '66666666-6666-4666-8666-666666666666',
      proposalId: PROPOSAL_ID,
      eventId: '77777777-7777-4777-8777-777777777777',
      status,
      executor: 'http-restart-v1',
      result: status === 'SUCCEEDED' ? { restarted: true } : null,
      error: status === 'FAILED' ? 'restart cooldown active' : null,
      startedAt: '2026-12-14T10:05:00Z',
      finishedAt: '2026-12-14T10:05:06Z',
      createdAt: '2026-12-14T10:05:00Z',
      updatedAt: '2026-12-14T10:05:06Z',
      verification: verified && { status: verified, checkedAt: '2026-12-14T10:07:00Z', details: {} },
    }
    server.use(
      http.post(`${API}/remediations/:id/approve`, () => {
        approved = true
        return HttpResponse.json(decided)
      }),
      http.get(`${API}/incidents/:id/remediations`, () => HttpResponse.json([approved ? decided : proposal()])),
      http.get(`${API}/remediations/:id/execution`, async () => {
        await finished
        return HttpResponse.json(execution)
      }),
    )
    const { user } = renderApp({ token: APPROVER_TOKEN, path: DETAIL })

    const scaleUp = await card('SCALE_UP')
    await user.click(scaleUp.getByRole('button', { name: 'Approve…' }))
    await user.click(scaleUp.getByRole('button', { name: 'Confirm approval' }))
    expect(await screen.findByText('Approved. Waiting for the execution…')).toBeInTheDocument()

    finish()
    expect(await screen.findByText(status)).toBeInTheDocument()
    expect(screen.queryByText(/Waiting for the execution/)).not.toBeInTheDocument()
  })
})
