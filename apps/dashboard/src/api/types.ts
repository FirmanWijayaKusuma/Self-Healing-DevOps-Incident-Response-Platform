// Response types of the core-api endpoints the dashboard uses. Instants are ISO-8601 strings.

export type Role = 'VIEWER' | 'INGEST' | 'APPROVER' | 'ADMIN'
export type Severity = 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW'
export type IncidentStatus = 'OPEN' | 'ACKNOWLEDGED' | 'RESOLVED'
export type InvestigationStatus = 'COMPLETED' | 'FAILED'
export type InvestigationFilter = InvestigationStatus | 'PENDING'
export type RiskLevel = 'LOW' | 'MEDIUM' | 'HIGH'
export type ProposalStatus = 'PROPOSED' | 'APPROVED' | 'REJECTED' | 'EXPIRED'
export type ExecutionStatus = 'RUNNING' | 'SUCCEEDED' | 'FAILED'
export type VerificationStatus = 'PENDING' | 'RECOVERED' | 'NOT_RECOVERED' | 'NOT_APPLICABLE'

/** A JSON value as stored in jsonb columns (raw payload, parameters, details, results). */
export type JsonValue = string | number | boolean | null | JsonValue[] | { [key: string]: JsonValue }
export type JsonObject = { [key: string]: JsonValue }

export interface Me {
  username: string
  role: Role
}

export interface InvestigationHeadline {
  status: InvestigationStatus
  priority: string | null
  category: string | null
  processorVersion: string
}

export interface IncidentListItem {
  id: string
  source: string
  serviceName: string
  severity: Severity
  title: string
  createdAt: string
  investigation: InvestigationHeadline | null
  pendingProposals: number
}

export interface IncidentPage {
  items: IncidentListItem[]
  nextCursor: string | null
}

/** The Alertmanager alert episode an incident came from (GET /api/v1/incidents/{id} only). */
export interface IncidentAlert {
  status: 'FIRING' | 'RESOLVED'
  alertname: string | null
  fingerprint: string
  startsAt: string
  lastSeenAt: string
  resolvedAt: string | null
}

export interface Incident {
  id: string
  source: string
  serviceName: string
  severity: Severity
  title: string
  rawPayload: JsonObject
  status: IncidentStatus
  createdAt: string
  /** null (or absent, before Task 008) unless the incident came from an Alertmanager alert. */
  alert?: IncidentAlert | null
}

/** One metric of the snapshot; null = no value (e.g. `now` of a service that is down). */
export interface MetricSummary {
  name: string
  unit: string
  now: number | null
  min: number | null
  max: number | null
  last: number | null
}

export interface ErrorTypeRate {
  errorType: string
  ratePerSecond: number
}

/** The Prometheus metrics the worker sent to the AI with the incident. */
export interface InvestigationEvidence {
  source: string
  window: { from: string; to: string; stepSeconds: number; incidentAgeSeconds: number }
  metrics: MetricSummary[]
  topErrorTypes: ErrorTypeRate[]
}

export interface Investigation {
  id: string
  incidentId: string
  eventId: string
  status: InvestigationStatus
  summary: string | null
  rootCause: string | null
  confidence: number | null
  recommendedActions: string[] | null
  priority: string | null
  category: string | null
  processorVersion: string
  /** null (or absent, before Task 010) when no metrics were sent to the AI. */
  evidence?: InvestigationEvidence | null
  createdAt: string
  updatedAt: string
}

export interface RemediationProposal {
  id: string
  incidentId: string
  investigationId: string
  actionType: string
  parameters: JsonObject
  riskLevel: RiskLevel
  rationale: string
  status: ProposalStatus
  decidedBy: string | null
  decisionReason: string | null
  decidedAt: string | null
  expiresAt: string
  createdAt: string
  updatedAt: string
}

/** Did the incident's alert resolve after a successful restart? Decided by the worker. */
export interface RemediationVerification {
  status: VerificationStatus
  checkedAt: string | null
  details: JsonObject
}

export interface RemediationExecution {
  id: string
  proposalId: string
  eventId: string
  status: ExecutionStatus
  executor: string
  result: JsonObject | null
  error: string | null
  startedAt: string
  finishedAt: string | null
  createdAt: string
  updatedAt: string
  /** Only for a successful RESTART_SERVICE. */
  verification: RemediationVerification | null
}

export interface AuditLogEntry {
  id: number
  incidentId: string | null
  entityType: string
  entityId: string
  action: string
  actor: string
  details: JsonObject
  createdAt: string
}

export interface UsageTokens {
  prompt: number
  cachedPrompt: number
  completion: number
  total: number
}

export interface UsageLatency {
  avg: number | null
  p95: number | null
}

export interface ModelUsage {
  provider: string
  model: string
  requests: number
  requestsByOutcome: Record<string, number>
  tokens: UsageTokens
  latencyMs: UsageLatency
  estimatedCostUsd: number | null
}

export interface AiUsageSummary {
  from: string
  to: string
  totalRequests: number
  requestsByOutcome: Record<string, number>
  tokens: UsageTokens
  latencyMs: UsageLatency
  estimatedCostUsd: number | null
  requestsWithCostEstimate: number
  byModel: ModelUsage[]
}

/** RFC 9457 problem detail, the error body of every core-api error. */
export interface Problem {
  type?: string
  title?: string
  status?: number
  detail?: string
  instance?: string
}
