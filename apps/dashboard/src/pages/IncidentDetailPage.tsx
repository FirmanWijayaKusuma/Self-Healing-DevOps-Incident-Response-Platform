import { useCallback, useEffect, useRef, useState } from 'react'
import { api, describeError, isNotFound } from '../api/client'
import type {
  AuditLogEntry,
  Incident,
  Investigation,
  RemediationExecution,
  RemediationProposal,
  RemediationVerification,
} from '../api/types'
import { canDecide, useMe } from '../auth/AuthContext'
import {
  Badge,
  ErrorMessage,
  JsonText,
  Loading,
  ProposalStatusBadge,
  RiskBadge,
  SeverityBadge,
  Time,
  VerificationBadge,
} from '../components/ui'
import { Link } from '../router'
import { DecisionPanel, type Decision } from './DecisionPanel'
import { Evidence } from './Evidence'

export const EXECUTION_POLL_MS = 2_000
// Longer than a real restart may take (REMEDIATION_RESTART_TIMEOUT_S, default 60 s).
export const EXECUTION_POLL_TIMEOUT_MS = 90_000
export const VERIFICATION_POLL_MS = 5_000

interface Detail {
  incident: Incident
  investigation: Investigation | null
  proposals: RemediationProposal[]
  auditLog: AuditLogEntry[]
  executions: Record<string, RemediationExecution | null>
}

type Watch = 'waiting' | 'timeout'

async function orNull<T>(promise: Promise<T>, notFoundTitle: string): Promise<T | null> {
  try {
    return await promise
  } catch (error) {
    if (isNotFound(error, notFoundTitle)) return null
    throw error
  }
}

async function loadDetail(id: string): Promise<Detail> {
  const [incident, investigation, proposals, auditLog] = await Promise.all([
    api.incident(id),
    orNull(api.investigation(id), 'Investigation not found'),
    api.proposals(id),
    api.auditLog(id),
  ])
  const approved = proposals.filter((proposal) => proposal.status === 'APPROVED')
  const executions = await Promise.all(
    approved.map((proposal) => orNull(api.execution(proposal.id), 'Remediation execution not found')),
  )
  return {
    incident,
    investigation,
    proposals,
    auditLog,
    executions: Object.fromEntries(approved.map((proposal, index) => [proposal.id, executions[index] ?? null])),
  }
}

function without<T>(record: Record<string, T>, key: string): Record<string, T> {
  const copy = { ...record }
  // eslint-disable-next-line @typescript-eslint/no-dynamic-delete -- a plain record keyed by proposal id
  delete copy[key]
  return copy
}

const VERIFICATION_TEXT: Record<RemediationVerification['status'], string> = {
  PENDING: 'waiting for the alert to resolve',
  RECOVERED: 'the alert resolved after the restart',
  NOT_RECOVERED: 'the alert did not resolve in time; escalate',
  NOT_APPLICABLE: 'no alert to verify against',
}

function Verification({ verification }: { verification: RemediationVerification }) {
  return (
    <p aria-label="Recovery verification">
      Recovery: <VerificationBadge status={verification.status} />{' '}
      <span className="muted">
        {VERIFICATION_TEXT[verification.status]}
        {verification.checkedAt && (
          <>
            {' '}
            · checked <Time value={verification.checkedAt} />
          </>
        )}
      </span>
    </p>
  )
}

const sleep = (ms: number) =>
  new Promise<void>((resolve) => {
    setTimeout(resolve, ms)
  })

export function IncidentDetailPage({ id }: { id: string }) {
  const me = useMe()
  const [detail, setDetail] = useState<Detail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notices, setNotices] = useState<Record<string, string>>({})
  const [watching, setWatching] = useState<Record<string, Watch>>({})
  const mounted = useRef(true)
  // A function, not a read of mounted.current: the value changes across awaits.
  const isMounted = useCallback(() => mounted.current, [])

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  const reload = useCallback(() => {
    loadDetail(id)
      .then((loaded) => {
        if (!mounted.current) return
        setDetail(loaded)
        setError(null)
      })
      .catch((reason: unknown) => {
        if (mounted.current) setError(describeError(reason))
      })
  }, [id])

  useEffect(() => {
    reload()
  }, [reload])

  /** After an approval: poll the execution until SUCCEEDED / FAILED, for at most EXECUTION_POLL_TIMEOUT_MS. */
  const watchExecution = useCallback(
    async (proposalId: string) => {
      setWatching((previous) => ({ ...previous, [proposalId]: 'waiting' }))
      const deadline = Date.now() + EXECUTION_POLL_TIMEOUT_MS
      while (isMounted()) {
        try {
          const execution = await api.execution(proposalId)
          if (!isMounted()) return
          setDetail((previous) =>
            previous ? { ...previous, executions: { ...previous.executions, [proposalId]: execution } } : previous,
          )
          if (execution.status !== 'RUNNING') {
            setWatching((previous) => without(previous, proposalId))
            reload()
            return
          }
        } catch (reason) {
          if (!isNotFound(reason, 'Remediation execution not found')) {
            if (isMounted()) {
              setNotices((previous) => ({ ...previous, [proposalId]: describeError(reason) }))
              setWatching((previous) => without(previous, proposalId))
            }
            return
          }
        }
        if (Date.now() + EXECUTION_POLL_MS > deadline) {
          setWatching((previous) => ({ ...previous, [proposalId]: 'timeout' }))
          return
        }
        await sleep(EXECUTION_POLL_MS)
      }
    },
    [reload, isMounted],
  )

  // Open recovery verifications (also those found when the page loads): poll until the worker has decided. A failed
  // poll is simply followed by the next one.
  const pendingVerifications = Object.values(detail?.executions ?? {})
    .filter((execution) => execution?.verification?.status === 'PENDING')
    .map((execution) => execution?.proposalId)
    .sort()
    .join(',')

  useEffect(() => {
    if (!pendingVerifications) return undefined
    const poll = async (proposalId: string) => {
      try {
        const execution = await api.execution(proposalId)
        if (!isMounted() || execution.verification?.status === 'PENDING') return
        setDetail((previous) =>
          previous ? { ...previous, executions: { ...previous.executions, [proposalId]: execution } } : previous,
        )
        reload() // the audit log and the alert changed too
      } catch {
        // keep polling
      }
    }
    const timer = setInterval(() => {
      for (const proposalId of pendingVerifications.split(',')) void poll(proposalId)
    }, VERIFICATION_POLL_MS)
    return () => {
      clearInterval(timer)
    }
  }, [pendingVerifications, reload, isMounted])

  const onDecided = (decision: Decision, updated: RemediationProposal) => {
    setNotices((previous) =>
      decision === 'approve' ? without(previous, updated.id) : { ...previous, [updated.id]: 'Rejected.' },
    )
    reload()
    if (decision === 'approve') {
      void watchExecution(updated.id)
    }
  }

  const onConflict = (proposalId: string, message: string) => {
    setNotices((previous) => ({ ...previous, [proposalId]: message }))
    reload()
  }

  if (!detail) {
    return (
      <section>
        <p>
          <Link to="/">← All incidents</Link>
        </p>
        <ErrorMessage message={error} />
        {!error && <Loading label="Loading incident…" />}
      </section>
    )
  }

  const { incident, investigation, proposals, auditLog, executions } = detail
  const mayDecide = canDecide(me)

  return (
    <article aria-labelledby="incident-heading" className="detail">
      <p>
        <Link to="/">← All incidents</Link>
      </p>
      <ErrorMessage message={error} />

      <header>
        <h1 id="incident-heading">{incident.title}</h1>
        <p>
          <SeverityBadge severity={incident.severity} /> <Badge tone="gray">{incident.status}</Badge>{' '}
          <span className="muted">
            {incident.serviceName} · from {incident.source} · <Time value={incident.createdAt} />
          </span>
        </p>
        {incident.alert ? (
          <p aria-label="Alert">
            Alert{incident.alert.alertname ? ` ${incident.alert.alertname}` : ''}:{' '}
            <Badge tone={incident.alert.status === 'FIRING' ? 'red' : 'green'}>{incident.alert.status}</Badge>{' '}
            <span className="muted">
              since <Time value={incident.alert.startsAt} />
              {incident.alert.resolvedAt ? (
                <>
                  {' '}
                  · resolved <Time value={incident.alert.resolvedAt} />
                </>
              ) : null}
            </span>
          </p>
        ) : null}
      </header>

      <section aria-labelledby="investigation-heading">
        <h2 id="investigation-heading">Investigation</h2>
        {investigation ? (
          <dl className="fields">
            <dt>Status</dt>
            <dd>
              <Badge tone={investigation.status === 'COMPLETED' ? 'green' : 'red'}>{investigation.status}</Badge>
            </dd>
            <dt>Summary</dt>
            <dd className="prose">{investigation.summary ?? '–'}</dd>
            <dt>Root cause</dt>
            <dd className="prose">{investigation.rootCause ?? '–'}</dd>
            <dt>Confidence</dt>
            <dd>{investigation.confidence === null ? '–' : `${Math.round(investigation.confidence * 100)} %`}</dd>
            <dt>Recommended actions</dt>
            <dd>
              {investigation.recommendedActions?.length ? (
                <ul>
                  {investigation.recommendedActions.map((action, index) => (
                    <li key={index}>{action}</li>
                  ))}
                </ul>
              ) : (
                '–'
              )}
            </dd>
            <dt>Priority / category</dt>
            <dd>
              {investigation.priority ?? '–'} / {investigation.category ?? '–'}
            </dd>
            <dt>Processor</dt>
            <dd>
              <code>{investigation.processorVersion}</code>
            </dd>
          </dl>
        ) : (
          <p className="muted">No investigation stored yet. The worker writes it after processing the incident.</p>
        )}
      </section>

      {investigation && <Evidence evidence={investigation.evidence ?? null} />}

      <section aria-labelledby="proposals-heading">
        <h2 id="proposals-heading">Remediation proposals</h2>
        {proposals.length === 0 && <p className="muted">No proposals for this incident.</p>}
        <ul className="cards">
          {proposals.map((proposal) => {
            const execution = executions[proposal.id] ?? null
            const finished = execution !== null && execution.status !== 'RUNNING'
            // A final result ends every "waiting" message, whichever request brought it.
            const watch = finished ? undefined : watching[proposal.id]
            const notice = notices[proposal.id] ?? (watch === 'waiting' && 'Approved. Waiting for the execution…')
            return (
              <li key={proposal.id} className="card" aria-label={`Proposal ${proposal.actionType}`}>
                <h3>
                  {proposal.actionType} <RiskBadge risk={proposal.riskLevel} />{' '}
                  <ProposalStatusBadge status={proposal.status} />
                </h3>
                <p className="prose">{proposal.rationale}</p>
                <dl className="fields">
                  <dt>Parameters</dt>
                  <dd>
                    <JsonText value={proposal.parameters} />
                  </dd>
                  <dt>{proposal.status === 'PROPOSED' ? 'Expires' : 'Expired / expires'}</dt>
                  <dd>
                    <Time value={proposal.expiresAt} />
                  </dd>
                  {proposal.decidedBy && (
                    <>
                      <dt>Decided by</dt>
                      <dd>
                        {proposal.decidedBy}, <Time value={proposal.decidedAt} />
                        {proposal.decisionReason && <> – “{proposal.decisionReason}”</>}
                      </dd>
                    </>
                  )}
                </dl>
                {notice && (
                  <p className="notice" role="status">
                    {notice}
                  </p>
                )}
                {proposal.status === 'APPROVED' && (
                  <div className="execution">
                    <h4>Execution</h4>
                    {execution ? (
                      <>
                        <p>
                          <Badge
                            tone={
                              execution.status === 'SUCCEEDED'
                                ? 'green'
                                : execution.status === 'FAILED'
                                  ? 'red'
                                  : 'blue'
                            }
                          >
                            {execution.status}
                          </Badge>{' '}
                          <span className="muted">
                            {execution.executor} · started <Time value={execution.startedAt} />
                            {execution.finishedAt && (
                              <>
                                {' '}
                                · finished <Time value={execution.finishedAt} />
                              </>
                            )}
                          </span>
                        </p>
                        {execution.result && <JsonText value={execution.result} />}
                        {execution.error && <p className="error">{execution.error}</p>}
                        {execution.verification && <Verification verification={execution.verification} />}
                      </>
                    ) : (
                      <p className="muted">Not executed yet.</p>
                    )}
                    {watch === 'waiting' && <Loading label="Waiting for the execution result…" />}
                    {watch === 'timeout' && (
                      <p className="notice" role="status">
                        No final result after {EXECUTION_POLL_TIMEOUT_MS / 1000} s. Reload the page later.
                      </p>
                    )}
                  </div>
                )}
                {mayDecide && proposal.status === 'PROPOSED' && (
                  <DecisionPanel
                    proposal={proposal}
                    onDecided={onDecided}
                    onConflict={(message) => {
                      onConflict(proposal.id, message)
                    }}
                  />
                )}
              </li>
            )
          })}
        </ul>
      </section>

      <section aria-labelledby="audit-heading">
        <h2 id="audit-heading">Audit log</h2>
        {auditLog.length === 0 ? (
          <p className="muted">No audit entries.</p>
        ) : (
          <ol className="timeline">
            {auditLog.map((entry) => (
              <li key={entry.id}>
                <Time value={entry.createdAt} /> <strong>{entry.action}</strong> by {entry.actor}{' '}
                <span className="muted">
                  ({entry.entityType} {entry.entityId.slice(0, 8)})
                </span>
                {Object.keys(entry.details).length > 0 && (
                  <details>
                    <summary>Details</summary>
                    <JsonText value={entry.details} />
                  </details>
                )}
              </li>
            ))}
          </ol>
        )}
      </section>

      <section aria-labelledby="payload-heading">
        <h2 id="payload-heading">Raw payload</h2>
        <JsonText value={incident.rawPayload} />
      </section>
    </article>
  )
}
