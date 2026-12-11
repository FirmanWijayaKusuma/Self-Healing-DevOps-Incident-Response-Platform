package com.incidentplatform.core.remediation;

import java.util.Arrays;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;

/**
 * The remediation action catalog (allowlist). Only these actions can be proposed, approved or rejected;
 * nothing is executed yet (task 005a).
 *
 * <p>Mirrored by the worker's {@code agent_worker/remediation.py} and by the CHECK constraints of Flyway V5.
 * {@code apps/ai-agent-worker/tests/test_remediation.py} parses the constants below and fails when the lists
 * differ, so keep every constant on one line in exactly this form:
 * {@code NAME(RiskLevel.X)} or {@code NAME(RiskLevel.X, new IntParameter("name", min, max))}.
 *
 * <p>Every action requires {@value #TARGET_SERVICE}, which must equal the incident's serviceName. The listed
 * {@link IntParameter}s are required as well; no other parameter is allowed.
 */
public enum RemediationAction {

    RESTART_SERVICE(RiskLevel.MEDIUM),
    SCALE_UP(RiskLevel.MEDIUM, new IntParameter("replicas", 1, 10)),
    ROLLBACK_DEPLOYMENT(RiskLevel.HIGH),
    CLEAR_CACHE(RiskLevel.LOW),
    NOTIFY_ONCALL(RiskLevel.LOW);

    public static final String TARGET_SERVICE = "targetService";

    private final RiskLevel risk;
    private final List<IntParameter> parameters;

    RemediationAction(RiskLevel risk, IntParameter... parameters) {
        this.risk = risk;
        this.parameters = List.of(parameters);
    }

    public RiskLevel risk() {
        return risk;
    }

    public List<IntParameter> parameters() {
        return parameters;
    }

    public Set<String> parameterNames() {
        Set<String> names = new LinkedHashSet<>();
        names.add(TARGET_SERVICE);
        parameters.forEach(parameter -> names.add(parameter.name()));
        return names;
    }

    public static Optional<RemediationAction> fromName(String name) {
        return Arrays.stream(values()).filter(action -> action.name().equals(name)).findFirst();
    }

    /**
     * The first rule the parameters break, or empty when they are valid. Same rules (and messages) as the
     * worker's {@code validate_parameters}. Messages never contain the parameter values.
     */
    public Optional<String> problem(Map<String, ?> values, String serviceName) {
        if (values == null) {
            return Optional.of("parameters must be an object");
        }
        Set<String> allowed = parameterNames();
        long unknown = values.keySet().stream().filter(key -> !allowed.contains(key)).count();
        if (unknown > 0) {
            return Optional.of("parameters has " + unknown + " key(s) not allowed for " + name());
        }
        List<String> missing = allowed.stream().filter(key -> !values.containsKey(key)).sorted().toList();
        if (!missing.isEmpty()) {
            return Optional.of("parameters is missing " + String.join(", ", missing));
        }
        if (!(values.get(TARGET_SERVICE) instanceof String target) || !target.equals(serviceName)) {
            return Optional.of("parameters." + TARGET_SERVICE + " must equal the incident's serviceName");
        }
        for (IntParameter parameter : parameters) {
            Optional<String> problem = parameter.problem(values.get(parameter.name()));
            if (problem.isPresent()) {
                return problem;
            }
        }
        return Optional.empty();
    }
}
