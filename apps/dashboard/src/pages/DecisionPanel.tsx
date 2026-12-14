import { useState, type SubmitEvent } from 'react'
import { ApiError, api, describeError } from '../api/client'
import type { RemediationProposal } from '../api/types'
import { ErrorMessage } from '../components/ui'

export type Decision = 'approve' | 'reject'

/** Whether the server will require a reason; the UI checks it first, the server still decides. */
export function reasonRequired(decision: Decision, proposal: RemediationProposal): boolean {
  return decision === 'reject' || proposal.riskLevel === 'HIGH'
}

const MAX_REASON = 2000

/**
 * Approve / reject one proposal. A click on "Approve" or "Reject" only opens this confirmation; nothing is sent
 * until "Confirm" is pressed.
 */
export function DecisionPanel({
  proposal,
  onDecided,
  onConflict,
}: {
  proposal: RemediationProposal
  onDecided: (decision: Decision, updated: RemediationProposal) => void
  /** 409: the proposal changed meanwhile. The parent shows the message and reloads (this panel then closes). */
  onConflict: (message: string) => void
}) {
  const [decision, setDecision] = useState<Decision | null>(null)
  const [reason, setReason] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const open = (next: Decision) => {
    setDecision(next)
    setReason('')
    setError(null)
  }

  if (decision === null) {
    return (
      <div className="actions">
        <button type="button" onClick={() => {
          open('approve')
        }}>
          Approve…
        </button>
        <button type="button" className="danger" onClick={() => {
          open('reject')
        }}>
          Reject…
        </button>
      </div>
    )
  }

  const required = reasonRequired(decision, proposal)
  const fieldId = `reason-${proposal.id}`
  const verb = decision === 'approve' ? 'Approve' : 'Reject'

  const onSubmit = async (event: SubmitEvent<HTMLFormElement>) => {
    event.preventDefault()
    const trimmed = reason.trim()
    if (required && !trimmed) {
      setError(
        decision === 'reject'
          ? 'A reason is required to reject a proposal.'
          : 'A reason is required to approve a HIGH-risk action.',
      )
      return
    }
    setBusy(true)
    setError(null)
    try {
      const updated =
        decision === 'approve'
          ? await api.approve(proposal.id, trimmed || undefined)
          : await api.reject(proposal.id, trimmed)
      setDecision(null)
      onDecided(decision, updated)
    } catch (reasonForFailure) {
      const message = describeError(reasonForFailure)
      if (reasonForFailure instanceof ApiError && reasonForFailure.status === 409) {
        setDecision(null)
        onConflict(message)
      } else {
        setError(message)
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <form
      className="decision"
      aria-label={`${verb} ${proposal.actionType}`}
      onSubmit={(event) => void onSubmit(event)}
      noValidate
    >
      <p>
        <strong>
          {verb} {proposal.actionType}
        </strong>{' '}
        for {typeof proposal.parameters.targetService === 'string' ? proposal.parameters.targetService : 'this service'}?
        {decision === 'approve' && ' The simulated executor runs it right after approval.'}
      </p>
      <label htmlFor={fieldId}>Reason {required ? '(required)' : '(optional)'}</label>
      <textarea
        id={fieldId}
        value={reason}
        maxLength={MAX_REASON}
        rows={3}
        required={required}
        aria-invalid={error && required && !reason.trim() ? true : undefined}
        autoFocus
        onChange={(event) => {
          setReason(event.target.value)
        }}
      />
      <ErrorMessage message={error} />
      <div className="actions">
        <button type="submit" className={decision === 'reject' ? 'danger' : undefined} disabled={busy}>
          {busy ? 'Sending…' : `Confirm ${decision === 'approve' ? 'approval' : 'rejection'}`}
        </button>
        <button type="button" className="secondary" disabled={busy} onClick={() => {
          setDecision(null)
        }}>
          Cancel
        </button>
      </div>
    </form>
  )
}
