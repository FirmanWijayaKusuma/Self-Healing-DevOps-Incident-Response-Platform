package com.incidentplatform.core.incident;

import jakarta.validation.Valid;
import java.net.URI;
import java.util.UUID;
import org.springframework.http.HttpStatus;
import org.springframework.http.ProblemDetail;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.servlet.support.ServletUriComponentsBuilder;

@RestController
@RequestMapping("/api/v1/incidents")
public class IncidentController {

    private final IncidentService service;
    private final IncidentListQuery listQuery;
    private final IncidentAlertLookup alerts;

    public IncidentController(IncidentService service, IncidentListQuery listQuery, IncidentAlertLookup alerts) {
        this.service = service;
        this.listQuery = listQuery;
        this.alerts = alerts;
    }

    /**
     * Newest first. {@code limit} 1..100 (default 20); {@code cursor} is the {@code nextCursor} of the previous
     * page; optional filters {@code severity}, {@code serviceName} (exact) and {@code investigationStatus}
     * (COMPLETED, FAILED, or PENDING = no investigation yet). Invalid parameters answer 400.
     */
    @GetMapping
    public IncidentPage list(@RequestParam(required = false) String limit,
            @RequestParam(required = false) String cursor,
            @RequestParam(required = false) String severity,
            @RequestParam(required = false) String serviceName,
            @RequestParam(required = false) String investigationStatus) {
        return listQuery.find(IncidentListQuery.Criteria.parse(limit, cursor, severity, serviceName,
                investigationStatus));
    }

    @PostMapping
    public ResponseEntity<IncidentResponse> create(@Valid @RequestBody CreateIncidentRequest request) {
        Incident incident = service.create(request);
        URI location = ServletUriComponentsBuilder.fromCurrentRequest()
                .path("/{id}")
                .buildAndExpand(incident.getId())
                .toUri();
        return ResponseEntity.created(location).body(IncidentResponse.from(incident));
    }

    @GetMapping("/{id}")
    public IncidentResponse get(@PathVariable UUID id) {
        Incident incident = service.get(id);
        return IncidentResponse.from(incident, alerts.forIncident(id).orElse(null));
    }

    @ExceptionHandler(IncidentNotFoundException.class)
    ProblemDetail handleNotFound(IncidentNotFoundException ex) {
        ProblemDetail problem = ProblemDetail.forStatusAndDetail(HttpStatus.NOT_FOUND, ex.getMessage());
        problem.setTitle("Incident not found");
        return problem;
    }

    @ExceptionHandler(InvalidIncidentQueryException.class)
    ProblemDetail handleInvalidQuery(InvalidIncidentQueryException ex) {
        ProblemDetail problem = ProblemDetail.forStatusAndDetail(HttpStatus.BAD_REQUEST, ex.getMessage());
        problem.setTitle("Invalid query");
        return problem;
    }
}
