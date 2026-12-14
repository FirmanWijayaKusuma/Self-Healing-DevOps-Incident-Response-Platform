package com.incidentplatform.core.remediation;

import com.incidentplatform.core.incident.Incident;
import com.incidentplatform.core.incident.IncidentNotFoundException;
import com.incidentplatform.core.incident.IncidentRepository;
import com.incidentplatform.core.outbox.OutboxEventRecorder;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * Human decisions on remediation proposals. core-api never executes an action itself.
 *
 * <p>A decision and its audit_logs row are written in one transaction. An approval also writes the
 * {@code remediation.approved} outbox event in that same transaction; the outbox publisher sends it to the
 * Redis stream {@code remediation.approved}, where the worker's (simulated) executor picks it up. Reject and
 * expiry write no event. The transaction is kept (not rolled back) when the decision is refused with 409, so a
 * proposal found expired is marked EXPIRED, with its own audit row, even though the request fails.
 */
@Service
public class RemediationService {

    static final String ENTITY_TYPE = "REMEDIATION_PROPOSAL";
    static final String SYSTEM_ACTOR = "core-api";

    private final RemediationRepository proposals;
    private final IncidentRepository incidents;
    private final OutboxEventRecorder outbox;

    public RemediationService(RemediationRepository proposals, IncidentRepository incidents,
            OutboxEventRecorder outbox) {
        this.proposals = proposals;
        this.incidents = incidents;
        this.outbox = outbox;
    }

    /** 404 when the proposal does not exist, or exists without an execution. */
    @Transactional(readOnly = true)
    public RemediationExecution execution(UUID proposalId) {
        if (proposals.findById(proposalId).isEmpty()) {
            throw new RemediationProposalNotFoundException(proposalId);
        }
        return proposals.findExecution(proposalId)
                .orElseThrow(() -> new RemediationExecutionNotFoundException(proposalId));
    }

    @Transactional(readOnly = true)
    public List<RemediationProposal> listForIncident(UUID incidentId) {
        requireIncident(incidentId);
        return proposals.findByIncident(incidentId);
    }

    @Transactional(readOnly = true)
    public List<AuditLogEntry> auditLog(UUID incidentId) {
        requireIncident(incidentId);
        return proposals.auditLogForIncident(incidentId);
    }

    /** {@code actor} is the username of the API token's owner; it becomes decided_by and the audit actor. */
    @Transactional(noRollbackFor = ProposalConflictException.class)
    public RemediationProposal approve(UUID id, DecisionRequest request, String actor) {
        return decide(id, ProposalStatus.APPROVED, request, actor);
    }

    @Transactional(noRollbackFor = ProposalConflictException.class)
    public RemediationProposal reject(UUID id, DecisionRequest request, String actor) {
        return decide(id, ProposalStatus.REJECTED, request, actor);
    }

    private RemediationProposal decide(UUID id, ProposalStatus decision, DecisionRequest request, String actor) {
        String reason = request.trimmedReason();
        RemediationProposal proposal = proposals.findById(id)
                .orElseThrow(() -> new RemediationProposalNotFoundException(id));
        // The V5 CHECK constraint only allows catalog actions; a row outside it would be a schema/catalog drift.
        RemediationAction action = RemediationAction.fromName(proposal.actionType())
                .orElseThrow(() -> ProposalConflictException.invalid(id, "actionType is not in the catalog"));
        boolean highRisk = action.risk() == RiskLevel.HIGH || RiskLevel.HIGH.name().equals(proposal.riskLevel());
        if (reason == null && decision == ProposalStatus.REJECTED) {
            throw new DecisionReasonRequiredException("A reason is required to reject a proposal");
        }
        if (reason == null && highRisk) {
            throw new DecisionReasonRequiredException(
                    "A reason is required to approve the HIGH-risk action " + action.name());
        }
        if (decision == ProposalStatus.APPROVED) {
            // The worker validated the proposal; check again before a person's approval is recorded.
            String serviceName = incidents.findById(proposal.incidentId()).map(Incident::getServiceName).orElse(null);
            action.problem(proposal.parameters(), serviceName).ifPresent(problem -> {
                throw ProposalConflictException.invalid(id, problem);
            });
        }

        if (proposals.decide(id, decision, actor, reason) == 1) {
            Map<String, Object> details = new LinkedHashMap<>();
            details.put("actionType", action.name());
            details.put("riskLevel", proposal.riskLevel());
            details.put("previousStatus", ProposalStatus.PROPOSED.name());
            details.put("reason", reason);
            proposals.appendAudit(proposal.incidentId(), ENTITY_TYPE, id, decision.name(), actor, details);
            RemediationProposal decided = proposals.findById(id).orElseThrow();
            if (decision == ProposalStatus.APPROVED) {
                // Same transaction: the approval, its audit row and the event commit or roll back together.
                outbox.record(RemediationEvents.approved(decided));
            }
            return decided;
        }

        // Not PROPOSED any more, or expired: re-read the committed state to tell which.
        RemediationProposal current = proposals.findById(id).orElseThrow();
        if (current.status() == ProposalStatus.EXPIRED) {
            if (proposals.expire(id) == 1) {
                Map<String, Object> details = new LinkedHashMap<>();
                details.put("actionType", action.name());
                details.put("riskLevel", proposal.riskLevel());
                details.put("expiresAt", current.expiresAt().toString());
                details.put("attemptedDecision", decision.name());
                details.put("attemptedBy", actor);
                proposals.appendAudit(current.incidentId(), ENTITY_TYPE, id, ProposalStatus.EXPIRED.name(),
                        SYSTEM_ACTOR, details);
            }
            throw ProposalConflictException.expired(id, current.expiresAt());
        }
        throw ProposalConflictException.alreadyDecided(id, current.status());
    }

    private void requireIncident(UUID incidentId) {
        if (!incidents.existsById(incidentId)) {
            throw new IncidentNotFoundException(incidentId);
        }
    }
}
