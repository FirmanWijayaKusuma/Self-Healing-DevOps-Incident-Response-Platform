// The only module that talks to core-api. It adds the Authorization header, turns error responses into
// ApiError, and reports a 401 to the app (which then drops the token and shows the login page).

import { getToken } from '../auth/tokenStore'
import type {
  AiUsageSummary,
  AuditLogEntry,
  Incident,
  IncidentPage,
  InvestigationFilter,
  Investigation,
  Me,
  Problem,
  RemediationExecution,
  RemediationProposal,
  Severity,
} from './types'

export class ApiError extends Error {
  readonly status: number
  readonly problem: Problem | null

  constructor(status: number, problem: Problem | null) {
    super(problem?.detail ?? problem?.title ?? `HTTP ${status}`)
    this.name = 'ApiError'
    this.status = status
    this.problem = problem
  }
}

/** The API could not be reached at all (network error, proxy down). */
export class NetworkError extends Error {
  constructor() {
    super('The API cannot be reached.')
    this.name = 'NetworkError'
  }
}

type UnauthorizedListener = () => void
let unauthorizedListener: UnauthorizedListener | null = null

/** Registers what to do on any 401 (one listener: the auth provider). Returns an unsubscribe function. */
export function onUnauthorized(listener: UnauthorizedListener): () => void {
  unauthorizedListener = listener
  return () => {
    if (unauthorizedListener === listener) {
      unauthorizedListener = null
    }
  }
}

type Query = Record<string, string | number | undefined>

interface RequestOptions {
  method?: 'GET' | 'POST'
  query?: Query
  body?: unknown
  /** A token to use instead of the stored one (login: check a token before storing it). */
  token?: string
}

function url(path: string, query: Query | undefined): string {
  // Absolute URL on the page's own origin: /api is served by the same nginx (or the Vite dev proxy).
  const target = new URL(`/api/v1${path}`, window.location.origin)
  if (query) {
    for (const [name, value] of Object.entries(query)) {
      if (value !== undefined && value !== '') {
        target.searchParams.set(name, String(value))
      }
    }
  }
  return target.toString()
}

async function readProblem(response: Response): Promise<Problem | null> {
  try {
    const body: unknown = await response.json()
    return typeof body === 'object' && body !== null ? body : null
  } catch {
    return null
  }
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const token = options.token ?? getToken()
  const headers = new Headers({ Accept: 'application/json' })
  if (token) {
    headers.set('Authorization', `Bearer ${token}`)
  }
  const init: RequestInit = { method: options.method ?? 'GET', headers, credentials: 'omit', cache: 'no-store' }
  if (options.body !== undefined) {
    headers.set('Content-Type', 'application/json')
    init.body = JSON.stringify(options.body)
  }

  let response: Response
  try {
    response = await fetch(url(path, options.query), init)
  } catch {
    throw new NetworkError()
  }

  if (!response.ok) {
    const problem = await readProblem(response)
    if (response.status === 401 && options.token === undefined) {
      unauthorizedListener?.()
    }
    throw new ApiError(response.status, problem)
  }
  const body: unknown = await response.json()
  return body as T
}

export interface IncidentListQuery {
  limit?: number
  cursor?: string
  severity?: Severity
  investigationStatus?: InvestigationFilter
}

export const api = {
  me: (token?: string) => request<Me>('/me', token === undefined ? {} : { token }),

  listIncidents: (query: IncidentListQuery) =>
    request<IncidentPage>('/incidents', {
      query: {
        limit: query.limit,
        cursor: query.cursor,
        severity: query.severity,
        investigationStatus: query.investigationStatus,
      },
    }),

  incident: (id: string) => request<Incident>(`/incidents/${encodeURIComponent(id)}`),

  investigation: (incidentId: string) =>
    request<Investigation>(`/incidents/${encodeURIComponent(incidentId)}/investigation`),

  proposals: (incidentId: string) =>
    request<RemediationProposal[]>(`/incidents/${encodeURIComponent(incidentId)}/remediations`),

  auditLog: (incidentId: string) =>
    request<AuditLogEntry[]>(`/incidents/${encodeURIComponent(incidentId)}/audit-log`),

  execution: (proposalId: string) =>
    request<RemediationExecution>(`/remediations/${encodeURIComponent(proposalId)}/execution`),

  approve: (proposalId: string, reason: string | undefined) =>
    request<RemediationProposal>(`/remediations/${encodeURIComponent(proposalId)}/approve`, {
      method: 'POST',
      body: reason ? { reason } : {},
    }),

  reject: (proposalId: string, reason: string) =>
    request<RemediationProposal>(`/remediations/${encodeURIComponent(proposalId)}/reject`, {
      method: 'POST',
      body: { reason },
    }),

  aiUsage: (from: string, to: string) => request<AiUsageSummary>('/ai-usage/summary', { query: { from, to } }),
}

/** A 404 with this problem title means "not stored yet" rather than "does not exist". */
export function isNotFound(error: unknown, title: string): boolean {
  return error instanceof ApiError && error.status === 404 && error.problem?.title === title
}

/** A clear, user-facing message for a failed request. */
export function describeError(error: unknown): string {
  if (error instanceof NetworkError) {
    return 'The API cannot be reached. Check that core-api is running, then try again.'
  }
  if (!(error instanceof ApiError)) {
    return 'Something went wrong. Try again.'
  }
  const detail = error.problem?.detail?.replace(/\.$/, '')
  switch (error.status) {
    case 400:
      return `The request was rejected: ${detail ?? 'invalid input'}.`
    case 401:
      return 'Your token is not valid (anymore). Sign in again.'
    case 403:
      return 'Your role does not allow this action.'
    case 404:
      return detail ? `${detail}.` : 'Not found.'
    case 409:
      return `This proposal can no longer be decided${detail ? `: ${detail}` : ''}. The page shows its current state.`
    case 503:
      return 'The API is temporarily unavailable. Try again in a moment.'
    default:
      return detail ? `${detail}.` : `The request failed (HTTP ${error.status}).`
  }
}
