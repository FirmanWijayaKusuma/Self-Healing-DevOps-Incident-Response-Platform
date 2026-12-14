// A fake core-api for the tests (MSW). It checks the Authorization header like the real one: unknown tokens get
// 401, and every request URL is recorded so tests can assert that no token ever appears in one.

import { HttpResponse, http } from 'msw'
import { setupServer } from 'msw/node'
import type {
  AuditLogEntry,
  Incident,
  IncidentListItem,
  Investigation,
  Me,
  Problem,
  RemediationProposal,
} from '../api/types'

export const TOKENS: Record<string, Me> = {
  'ipt_viewer-token-for-tests-0000000000000000000000': { username: 'vera', role: 'VIEWER' },
  'ipt_approver-token-for-tests-00000000000000000000': { username: 'alice', role: 'APPROVER' },
  'ipt_admin-token-for-tests-0000000000000000000000': { username: 'firman', role: 'ADMIN' },
  'ipt_ingest-token-for-tests-000000000000000000000': { username: 'alertmanager', role: 'INGEST' },
}
export const VIEWER_TOKEN = 'ipt_viewer-token-for-tests-0000000000000000000000'
export const APPROVER_TOKEN = 'ipt_approver-token-for-tests-00000000000000000000'

export const INCIDENT_ID = '11111111-1111-4111-8111-111111111111'
export const PROPOSAL_ID = '22222222-2222-4222-8222-222222222222'
export const HIGH_PROPOSAL_ID = '33333333-3333-4333-8333-333333333333'

export const API = 'http://localhost:3000/api/v1'

export function problem(status: number, title: string, detail: string): Response {
  const body: Problem = { type: 'about:blank', title, status, detail, instance: '/api/v1' }
  return HttpResponse.json(body, { status, headers: { 'Content-Type': 'application/problem+json' } })
}

export function listItem(overrides: Partial<IncidentListItem> = {}): IncidentListItem {
  return {
    id: INCIDENT_ID,
    source: 'prometheus',
    serviceName: 'checkout',
    severity: 'HIGH',
    title: '5xx spike on checkout',
    createdAt: '2026-12-14T10:00:00Z',
    investigation: { status: 'COMPLETED', priority: 'P1', category: 'errors', processorVersion: 'litellm:deepseek' },
    pendingProposals: 2,
    ...overrides,
  }
}

export function incident(overrides: Partial<Incident> = {}): Incident {
  return {
    id: INCIDENT_ID,
    source: 'prometheus',
    serviceName: 'checkout',
    severity: 'HIGH',
    title: '5xx spike on checkout',
    rawPayload: { alertname: 'HighErrorRate' },
    status: 'OPEN',
    createdAt: '2026-12-14T10:00:00Z',
    ...overrides,
  }
}

export function investigation(overrides: Partial<Investigation> = {}): Investigation {
  return {
    id: '44444444-4444-4444-8444-444444444444',
    incidentId: INCIDENT_ID,
    eventId: '55555555-5555-4555-8555-555555555555',
    status: 'COMPLETED',
    summary: 'Checkout returns 5xx since the last deploy.',
    rootCause: 'A bad release.',
    confidence: 0.82,
    recommendedActions: ['Roll back the release'],
    priority: 'P1',
    category: 'errors',
    processorVersion: 'litellm:deepseek/deepseek-flash',
    createdAt: '2026-12-14T10:01:00Z',
    updatedAt: '2026-12-14T10:01:00Z',
    ...overrides,
  }
}

export function proposal(overrides: Partial<RemediationProposal> = {}): RemediationProposal {
  return {
    id: PROPOSAL_ID,
    incidentId: INCIDENT_ID,
    investigationId: '44444444-4444-4444-8444-444444444444',
    actionType: 'SCALE_UP',
    parameters: { targetService: 'checkout', replicas: 3 },
    riskLevel: 'MEDIUM',
    rationale: 'The queue is backing up.',
    status: 'PROPOSED',
    decidedBy: null,
    decisionReason: null,
    decidedAt: null,
    expiresAt: '2026-12-15T10:00:00Z',
    createdAt: '2026-12-14T10:01:00Z',
    updatedAt: '2026-12-14T10:01:00Z',
    ...overrides,
  }
}

export const AUDIT: AuditLogEntry[] = [
  {
    id: 1,
    incidentId: INCIDENT_ID,
    entityType: 'REMEDIATION_PROPOSAL',
    entityId: PROPOSAL_ID,
    action: 'PROPOSED',
    actor: 'ai-agent-worker',
    details: {},
    createdAt: '2026-12-14T10:01:00Z',
  },
]

function caller(request: Request): Me | null {
  const header = request.headers.get('Authorization') ?? ''
  const token = header.startsWith('Bearer ') ? header.slice('Bearer '.length) : ''
  return TOKENS[token] ?? null
}

const unauthorized = () => problem(401, 'Unauthorized', 'A valid API token is required')

/** Default handlers: one incident with one MEDIUM and one HIGH proposal. Tests override with server.use. */
export const handlers = [
  http.get(`${API}/me`, ({ request }) => {
    const me = caller(request)
    return me ? HttpResponse.json(me) : unauthorized()
  }),
  http.get(`${API}/incidents`, ({ request }) =>
    caller(request) ? HttpResponse.json({ items: [listItem()], nextCursor: null }) : unauthorized(),
  ),
  http.get(`${API}/incidents/:id`, ({ request }) => (caller(request) ? HttpResponse.json(incident()) : unauthorized())),
  http.get(`${API}/incidents/:id/investigation`, ({ request }) =>
    caller(request) ? HttpResponse.json(investigation()) : unauthorized(),
  ),
  http.get(`${API}/incidents/:id/remediations`, ({ request }) =>
    caller(request)
      ? HttpResponse.json([
          proposal(),
          proposal({
            id: HIGH_PROPOSAL_ID,
            actionType: 'ROLLBACK_DEPLOYMENT',
            riskLevel: 'HIGH',
            parameters: { targetService: 'checkout' },
          }),
        ])
      : unauthorized(),
  ),
  http.get(`${API}/incidents/:id/audit-log`, ({ request }) => (caller(request) ? HttpResponse.json(AUDIT) : unauthorized())),
  http.get(`${API}/remediations/:id/execution`, ({ request }) =>
    caller(request) ? problem(404, 'Remediation execution not found', 'none yet') : unauthorized(),
  ),
]

export const server = setupServer(...handlers)

export const requestUrls: string[] = []
server.events.on('request:start', ({ request }) => {
  requestUrls.push(request.url)
})
