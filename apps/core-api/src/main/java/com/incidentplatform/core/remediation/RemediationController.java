package com.incidentplatform.core.remediation;

import com.incidentplatform.core.incident.IncidentNotFoundException;
import com.incidentplatform.core.security.ApiPrincipal;
import jakarta.validation.Valid;
import java.util.List;
import java.util.UUID;
import org.springframework.http.HttpStatus;
import org.springframework.http.ProblemDetail;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;

/**
 * Remediation proposals, their execution and their audit log. Approving records a human decision and queues a
 * {@code remediation.approved} event (outbox); the worker's executor runs it, core-api never does.
 * The actor of a decision is the owner of the API token (SecurityConfig: APPROVER or ADMIN); the body carries only
 * the optional {@code reason}.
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

    /** The body ({@code {"reason": ...}}) is optional: an approval of a LOW/MEDIUM action needs no reason. */
    @PostMapping("/api/v1/remediations/{id}/approve")
    public RemediationProposal approve(@PathVariable UUID id,
            @Valid @RequestBody(required = false) DecisionRequest request,
            @AuthenticationPrincipal ApiPrincipal principal) {
        return service.approve(id, checked(request), principal.username());
    }

    @PostMapping("/api/v1/remediations/{id}/reject")
    public RemediationProposal reject(@PathVariable UUID id,
            @Valid @RequestBody(required = false) DecisionRequest request,
            @AuthenticationPrincipal ApiPrincipal principal) {
        return service.reject(id, checked(request), principal.username());
    }

    private static DecisionRequest checked(DecisionRequest request) {
        if (request == null) {
            return DecisionRequest.empty();
        }
        if (request.sendsActor()) {
            throw new ActorInRequestBodyException();
        }
        return request;
    }

    @GetMapping("/api/v1/incidents/{id}/audit-log")
    public List<AuditLogEntry> auditLog(@PathVariable UUID id) {
        return service.auditLog(id);
    }

    /** Read-only: the worker writes executions and their recovery verification. 404 until there is an execution. */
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

    @ExceptionHandler(ActorInRequestBodyException.class)
    ProblemDetail handleActorInBody(ActorInRequestBodyException ex) {
        return problem(HttpStatus.BAD_REQUEST, "Actor not allowed", ex.getMessage());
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
