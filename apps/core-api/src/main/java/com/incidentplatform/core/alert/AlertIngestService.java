package com.incidentplatform.core.alert;

import com.incidentplatform.core.alert.AlertmanagerAlert.Firing;
import com.incidentplatform.core.alert.AlertmanagerAlert.Parsed;
import com.incidentplatform.core.alert.AlertmanagerAlert.Resolved;
import com.incidentplatform.core.alert.AlertmanagerAlert.Skipped;
import com.incidentplatform.core.incident.CreateIncidentRequest;
import com.incidentplatform.core.incident.Incident;
import com.incidentplatform.core.incident.IncidentService;
import jakarta.persistence.EntityManager;
import jakarta.validation.ConstraintViolation;
import jakarta.validation.Validator;
import java.time.Clock;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import tools.jackson.databind.JsonNode;

/**
 * Turns the alerts of one Alertmanager webhook into incidents. Each alert runs in its own transaction, so a skipped
 * or deduplicated alert never rolls back another one. Database errors are not swallowed: they fail the request
 * (5xx) and Alertmanager retries the whole notification, which is safe because every alert is idempotent per
 * episode (fingerprint, startsAt).
 */
@Service
public class AlertIngestService {

    private static final Logger log = LoggerFactory.getLogger(AlertIngestService.class);

    private final IncidentService incidents;
    private final AlertReceiptRepository receipts;
    private final Validator validator;
    private final EntityManager entityManager;
    private final TransactionTemplate transactions;
    private final Clock clock;

    public AlertIngestService(IncidentService incidents, AlertReceiptRepository receipts, Validator validator,
            EntityManager entityManager, PlatformTransactionManager transactionManager, Clock clock) {
        this.incidents = incidents;
        this.receipts = receipts;
        this.validator = validator;
        this.entityManager = entityManager;
        this.transactions = new TransactionTemplate(transactionManager);
        this.clock = clock;
    }

    public AlertIngestResult ingest(JsonNode alerts, String actor) {
        AlertIngestResult.Builder result = AlertIngestResult.builder();
        for (int index = 0; index < alerts.size(); index++) {
            Parsed parsed = AlertmanagerAlert.parse(alerts.get(index), clock.instant());
            switch (parsed) {
                case Skipped skipped -> result.skipped(index, skipped.reason());
                case Firing firing -> firing(index, firing, result);
                case Resolved resolved -> resolved(resolved, actor, result);
            }
        }
        AlertIngestResult done = result.build();
        log.info("Alertmanager webhook from {}: created={} deduplicated={} resolved={} ignored={} skipped={}", actor,
                done.created(), done.deduplicated(), done.resolved(), done.ignored(), done.skipped());
        return done;
    }

    private void firing(int index, Firing firing, AlertIngestResult.Builder result) {
        String invalid = invalidField(firing.incident());
        if (invalid != null) {
            result.skipped(index, "incident field " + invalid + " is invalid");
            return;
        }
        // Fast path for repeated notifications of a known episode: no incident is built at all.
        if (Boolean.TRUE.equals(transactions.execute(tx -> receipts.touch(firing.fingerprint(), firing.startsAt())))) {
            result.deduplicated();
            return;
        }
        UUID created = transactions.execute(tx -> {
            // The same path as POST /api/v1/incidents: incident + incident.created outbox event, one transaction.
            Incident incident = incidents.create(firing.incident());
            entityManager.flush();   // the receipt's foreign key needs the incident row
            if (receipts.claim(firing.fingerprint(), firing.startsAt(), incident.getId(), firing.alertname(),
                    incident.getServiceName())) {
                return incident.getId();
            }
            // A concurrent webhook claimed this episode first: undo the incident and its outbox event.
            tx.setRollbackOnly();
            return null;
        });
        if (created != null) {
            result.created(created);
            return;
        }
        transactions.executeWithoutResult(tx -> receipts.touch(firing.fingerprint(), firing.startsAt()));
        result.deduplicated();
    }

    private void resolved(Resolved resolved, String actor, AlertIngestResult.Builder result) {
        boolean changed = Boolean.TRUE.equals(transactions.execute(tx ->
                receipts.resolve(resolved.fingerprint(), resolved.startsAt(), resolved.endsAt())
                        .map(receipt -> {
                            receipts.auditResolved(receipt, resolved.fingerprint(), resolved.startsAt(),
                                    resolved.endsAt(), actor);
                            return true;
                        })
                        .orElse(false)));
        if (changed) {
            result.resolved();
        } else {
            // No receipt (never seen, or skipped when it fired) or already resolved: nothing to do.
            result.ignored();
        }
    }

    /** The first invalid field by the same Bean Validation rules as POST /api/v1/incidents, or null. */
    private String invalidField(CreateIncidentRequest request) {
        Set<ConstraintViolation<CreateIncidentRequest>> violations = validator.validate(request);
        return violations.stream()
                .map(violation -> violation.getPropertyPath().toString())
                .min(Comparator.naturalOrder())
                .orElse(null);
    }

    /** Counts and ids of one webhook. */
    public record AlertIngestResult(int created, int deduplicated, int resolved, int ignored, int skipped,
            List<UUID> incidentIds, List<SkippedAlert> skippedAlerts) {

        public record SkippedAlert(int index, String reason) {
        }

        static Builder builder() {
            return new Builder();
        }

        static final class Builder {
            private int deduplicated;
            private int resolved;
            private int ignored;
            private final List<UUID> incidentIds = new ArrayList<>();
            private final List<SkippedAlert> skipped = new ArrayList<>();

            void created(UUID id) {
                incidentIds.add(id);
            }

            void deduplicated() {
                deduplicated++;
            }

            void resolved() {
                resolved++;
            }

            void ignored() {
                ignored++;
            }

            void skipped(int index, String reason) {
                skipped.add(new SkippedAlert(index, reason));
            }

            AlertIngestResult build() {
                return new AlertIngestResult(incidentIds.size(), deduplicated, resolved, ignored, skipped.size(),
                        List.copyOf(incidentIds), List.copyOf(skipped));
            }
        }
    }
}
