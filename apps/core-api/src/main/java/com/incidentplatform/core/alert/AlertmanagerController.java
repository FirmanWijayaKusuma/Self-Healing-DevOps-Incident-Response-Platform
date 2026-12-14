package com.incidentplatform.core.alert;

import com.incidentplatform.core.alert.AlertIngestService.AlertIngestResult;
import com.incidentplatform.core.security.ApiPrincipal;
import jakarta.servlet.http.HttpServletRequest;
import java.io.IOException;
import java.io.InputStream;
import org.springframework.http.HttpStatus;
import org.springframework.http.ProblemDetail;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RestController;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/**
 * {@code POST /api/v1/alerts/alertmanager}: the Alertmanager webhook receiver (INGEST or ADMIN token). Accepts the
 * webhook payload version 4: {@code {version, groupKey, status, receiver, alerts: [...]}}.
 *
 * <ul>
 *   <li>Body larger than {@value #MAX_BODY_BYTES} bytes → 413; it is never read past that limit.</li>
 *   <li>Not JSON, not an object, {@code version} not "4", {@code alerts} not an array or more than
 *       {@value #MAX_ALERTS} alerts → 400.</li>
 *   <li>Otherwise 200 with the counts; a malformed alert is skipped and counted, it does not fail the batch.</li>
 * </ul>
 */
@RestController
public class AlertmanagerController {

    static final int MAX_BODY_BYTES = 256 * 1024;
    static final int MAX_ALERTS = 100;

    private final AlertIngestService service;
    private final JsonMapper json;

    public AlertmanagerController(AlertIngestService service, JsonMapper json) {
        this.service = service;
        this.json = json;
    }

    @PostMapping("/api/v1/alerts/alertmanager")
    public AlertIngestResult receive(HttpServletRequest request, @AuthenticationPrincipal ApiPrincipal principal)
            throws IOException {
        JsonNode body = parse(readBounded(request));
        if (!body.isObject()) {
            throw new InvalidAlertPayloadException("the body must be a JSON object");
        }
        JsonNode version = body.get("version");
        if (version == null || !version.isString() || !"4".equals(version.stringValue())) {
            throw new InvalidAlertPayloadException("version must be \"4\" (Alertmanager webhook payload)");
        }
        JsonNode alerts = body.get("alerts");
        if (alerts == null || !alerts.isArray()) {
            throw new InvalidAlertPayloadException("alerts must be an array");
        }
        if (alerts.size() > MAX_ALERTS) {
            throw new InvalidAlertPayloadException("at most " + MAX_ALERTS + " alerts per request");
        }
        return service.ingest(alerts, principal.username());
    }

    static byte[] readBounded(HttpServletRequest request) throws IOException {
        if (request.getContentLengthLong() > MAX_BODY_BYTES) {
            throw new AlertPayloadTooLargeException();
        }
        // Content-Length can be absent (chunked) or wrong: read at most one byte past the limit.
        try (InputStream in = request.getInputStream()) {
            byte[] body = in.readNBytes(MAX_BODY_BYTES + 1);
            if (body.length > MAX_BODY_BYTES) {
                throw new AlertPayloadTooLargeException();
            }
            return body;
        }
    }

    private JsonNode parse(byte[] body) {
        if (body.length == 0) {
            throw new InvalidAlertPayloadException("the body is empty");
        }
        try {
            return json.readTree(body);
        } catch (JacksonException e) {
            throw new InvalidAlertPayloadException("the body is not valid JSON");
        }
    }

    @ExceptionHandler(InvalidAlertPayloadException.class)
    ProblemDetail handleInvalid(InvalidAlertPayloadException ex) {
        ProblemDetail problem = ProblemDetail.forStatusAndDetail(HttpStatus.BAD_REQUEST, ex.getMessage());
        problem.setTitle("Invalid alert payload");
        return problem;
    }

    @ExceptionHandler(AlertPayloadTooLargeException.class)
    ProblemDetail handleTooLarge(AlertPayloadTooLargeException ex) {
        ProblemDetail problem = ProblemDetail.forStatusAndDetail(HttpStatus.CONTENT_TOO_LARGE,
                "The body must not be larger than " + MAX_BODY_BYTES + " bytes.");
        problem.setTitle("Payload too large");
        return problem;
    }

    static final class InvalidAlertPayloadException extends RuntimeException {
        InvalidAlertPayloadException(String message) {
            super(message);
        }
    }

    static final class AlertPayloadTooLargeException extends RuntimeException {
        AlertPayloadTooLargeException() {
            super("payload too large");
        }
    }
}
