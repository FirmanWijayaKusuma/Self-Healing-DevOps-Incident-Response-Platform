// Small presentational pieces. Everything from the API is rendered as React text children (escaped), never
// as HTML: titles, summaries and payloads come from alert sources and AI models.

import type { JsonValue, ProposalStatus, RiskLevel, Severity, VerificationStatus } from '../api/types'

type Tone = 'red' | 'orange' | 'yellow' | 'green' | 'blue' | 'gray'

export function Badge({ tone, children }: { tone: Tone; children: string | number }) {
  return <span className={`badge badge-${tone}`}>{children}</span>
}

const SEVERITY_TONE: Record<Severity, Tone> = { CRITICAL: 'red', HIGH: 'orange', MEDIUM: 'yellow', LOW: 'gray' }
const RISK_TONE: Record<RiskLevel, Tone> = { HIGH: 'red', MEDIUM: 'yellow', LOW: 'green' }
const STATUS_TONE: Record<ProposalStatus, Tone> = {
  PROPOSED: 'blue',
  APPROVED: 'green',
  REJECTED: 'gray',
  EXPIRED: 'gray',
}

const VERIFICATION_TONE: Record<VerificationStatus, Tone> = {
  PENDING: 'blue',
  RECOVERED: 'green',
  NOT_RECOVERED: 'red',
  NOT_APPLICABLE: 'gray',
}

export function SeverityBadge({ severity }: { severity: Severity }) {
  return <Badge tone={SEVERITY_TONE[severity]}>{severity}</Badge>
}

export function RiskBadge({ risk }: { risk: RiskLevel }) {
  return <Badge tone={RISK_TONE[risk]}>{`${risk} risk`}</Badge>
}

export function ProposalStatusBadge({ status }: { status: ProposalStatus }) {
  return <Badge tone={STATUS_TONE[status]}>{status}</Badge>
}

export function VerificationBadge({ status }: { status: VerificationStatus }) {
  return <Badge tone={VERIFICATION_TONE[status]}>{status}</Badge>
}

export function ErrorMessage({ message }: { message: string | null }) {
  if (!message) return null
  return (
    <p className="error" role="alert">
      {message}
    </p>
  )
}

export function Loading({ label = 'Loading…' }: { label?: string }) {
  return (
    <p className="muted" role="status">
      {label}
    </p>
  )
}

const dateTime = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'medium' })

export function Time({ value }: { value: string | null }) {
  if (!value) return <span className="muted">–</span>
  const date = new Date(value)
  return <time dateTime={value}>{Number.isNaN(date.getTime()) ? value : dateTime.format(date)}</time>
}

/** JSON (payloads, parameters, details) shown as indented text. */
export function JsonText({ value }: { value: JsonValue }) {
  return <pre className="json">{JSON.stringify(value, null, 2)}</pre>
}
