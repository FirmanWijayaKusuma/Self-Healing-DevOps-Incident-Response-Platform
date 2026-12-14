package com.incidentplatform.core.remediation;

import com.incidentplatform.core.incident.IncidentNotFoundException;
import jakarta.validation.Valid;
import java.util.List;
import java.util.UUID;
import org.springframework.http.HttpStatus;
import org.springframework.http.ProblemDetail;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;

/**
 * Remediation proposals, their execution and their audit log. Approving records a human decision and queues a
 * {@code remediation.approved} event (outbox); the worker's simulated executor runs it, core-api never does.
 * No authentication yet: the actor comes from the request body (demo stage only).
 */
@RestController
public class RemediationController {

    private final RemediationService service;

    public RemediationController(RemediationService service) {
        this.service = service;
    }

    @GetMapping("/api/v1/incidents/{id}/remediations")
    public List<RemediationProposal> list(@PathVariable UUID id) {
        return service.listForIncident(id);
    }

    @PostMapping("/api/v1/remediations/{id}/approve")
    public RemediationProposal approve(@PathVariable UUID id, @Valid @RequestBody DecisionRequest request) {
        return service.approve(id, request);
    }

    @PostMapping("/api/v1/remediations/{id}/reject")
    public RemediationProposal reject(@PathVariable UUID id, @Valid @RequestBody DecisionRequest request) {
        return service.reject(id, request);
    }

    @GetMapping("/api/v1/incidents/{id}/audit-log")
    public List<AuditLogEntry> auditLog(@PathVariable UUID id) {
        return service.auditLog(id);
    }

    /** Read-only: the worker's executor writes executions. 404 until the proposal has one. */
    @GetMapping("/api/v1/remediations/{id}/execution")
    public RemediationExecution execution(@PathVariable UUID id) {
        return service.execution(id);
    }

    @ExceptionHandler(RemediationExecutionNotFoundException.class)
    ProblemDetail handleExecutionNotFound(RemediationExecutionNotFoundException ex) {
        return problem(HttpStatus.NOT_FOUND, "Remediation execution not found", ex.getMessage());
    }

    @ExceptionHandler(IncidentNotFoundException.class)
    ProblemDetail handleIncidentNotFound(IncidentNotFoundException ex) {
        return problem(HttpStatus.NOT_FOUND, "Incident not found", ex.getMessage());
    }

    @ExceptionHandler(RemediationProposalNotFoundException.class)
    ProblemDetail handleProposalNotFound(RemediationProposalNotFoundException ex) {
        return problem(HttpStatus.NOT_FOUND, "Remediation proposal not found", ex.getMessage());
    }

    @ExceptionHandler(DecisionReasonRequiredException.class)
    ProblemDetail handleReasonRequired(DecisionReasonRequiredException ex) {
        return problem(HttpStatus.BAD_REQUEST, "Reason required", ex.getMessage());
    }

    @ExceptionHandler(ProposalConflictException.class)
    ProblemDetail handleConflict(ProposalConflictException ex) {
        return problem(HttpStatus.CONFLICT, ex.title(), ex.getMessage());
    }

    private static ProblemDetail problem(HttpStatus status, String title, String detail) {
        ProblemDetail problem = ProblemDetail.forStatusAndDetail(status, detail);
        problem.setTitle(title);
        return problem;
    }
}
