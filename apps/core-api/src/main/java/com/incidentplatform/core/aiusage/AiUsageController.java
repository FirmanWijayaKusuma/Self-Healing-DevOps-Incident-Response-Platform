package com.incidentplatform.core.aiusage;

import java.time.Clock;
import org.springframework.http.HttpStatus;
import org.springframework.http.ProblemDetail;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

/** Read-only summary of the worker's requests to the AI gateway (tokens, latency, estimated cost). */
@RestController
public class AiUsageController {

    private final AiUsageService service;
    private final Clock clock;

    public AiUsageController(AiUsageService service, Clock clock) {
        this.service = service;
        this.clock = clock;
    }

    /**
     * {@code GET /api/v1/ai-usage/summary?from=...&to=...}: window {@code [from, to)}, ISO-8601 timestamps
     * with offset. Defaults to the last 24 hours; at most 31 days; 400 for invalid values.
     */
    @GetMapping("/api/v1/ai-usage/summary")
    public AiUsageSummary summary(@RequestParam(required = false) String from,
            @RequestParam(required = false) String to) {
        return service.summarize(UsageWindow.resolve(from, to, clock.instant()));
    }

    @ExceptionHandler(InvalidUsageWindowException.class)
    ProblemDetail handleInvalidWindow(InvalidUsageWindowException ex) {
        ProblemDetail problem = ProblemDetail.forStatusAndDetail(HttpStatus.BAD_REQUEST, ex.getMessage());
        problem.setTitle("Invalid time range");
        return problem;
    }
}
