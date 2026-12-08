package com.incidentplatform.core.investigation;

import com.incidentplatform.core.incident.IncidentNotFoundException;
import java.util.UUID;
import org.springframework.http.HttpStatus;
import org.springframework.http.ProblemDetail;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RestController;

/** Read-only access to investigations produced by the ai-agent-worker. */
@RestController
public class InvestigationController {

    private final InvestigationService service;

    public InvestigationController(InvestigationService service) {
        this.service = service;
    }

    @GetMapping("/api/v1/incidents/{id}/investigation")
    public InvestigationResponse get(@PathVariable UUID id) {
        return InvestigationResponse.from(service.getForIncident(id));
    }

    @ExceptionHandler(InvestigationNotFoundException.class)
    ProblemDetail handleInvestigationNotFound(InvestigationNotFoundException ex) {
        ProblemDetail problem = ProblemDetail.forStatusAndDetail(HttpStatus.NOT_FOUND, ex.getMessage());
        problem.setTitle("Investigation not found");
        return problem;
    }

    @ExceptionHandler(IncidentNotFoundException.class)
    ProblemDetail handleIncidentNotFound(IncidentNotFoundException ex) {
        ProblemDetail problem = ProblemDetail.forStatusAndDetail(HttpStatus.NOT_FOUND, ex.getMessage());
        problem.setTitle("Incident not found");
        return problem;
    }
}
