package com.incidentplatform.core.remediation;

import static org.assertj.core.api.Assertions.assertThat;

import java.math.BigInteger;
import java.util.Arrays;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

/**
 * The Java side of the catalog. The worker's tests/test_remediation.py compares this enum with its own
 * catalog and with Flyway V5.
 */
class RemediationActionTest {

    private static final String SERVICE = "checkout";

    private static Map<String, Object> params(Object... keyValues) {
        Map<String, Object> map = new HashMap<>();
        for (int i = 0; i < keyValues.length; i += 2) {
            map.put((String) keyValues[i], keyValues[i + 1]);
        }
        return map;
    }

    @Test
    void catalogIsTheAgreedAllowlist() {
        assertThat(Arrays.stream(RemediationAction.values()).map(a -> a.name() + ":" + a.risk()).toList())
                .containsExactly("RESTART_SERVICE:MEDIUM", "SCALE_UP:MEDIUM", "ROLLBACK_DEPLOYMENT:HIGH",
                        "CLEAR_CACHE:LOW", "NOTIFY_ONCALL:LOW");
        assertThat(RemediationAction.SCALE_UP.parameters()).containsExactly(new IntParameter("replicas", 1, 10));
        assertThat(RemediationAction.SCALE_UP.parameterNames()).containsExactly("targetService", "replicas");
        assertThat(RemediationAction.RESTART_SERVICE.parameterNames()).containsExactly("targetService");
        assertThat(RemediationAction.fromName("SCALE_UP")).contains(RemediationAction.SCALE_UP);
        assertThat(RemediationAction.fromName("scale_up")).isEmpty();
        assertThat(RemediationAction.fromName("DROP_DATABASE")).isEmpty();
        assertThat(RemediationAction.fromName(null)).isEmpty();
    }

    static Stream<Arguments> validParameters() {
        return Stream.of(
                Arguments.of(RemediationAction.RESTART_SERVICE, params("targetService", SERVICE)),
                Arguments.of(RemediationAction.SCALE_UP, params("targetService", SERVICE, "replicas", 1)),
                Arguments.of(RemediationAction.SCALE_UP, params("targetService", SERVICE, "replicas", 10L)),
                Arguments.of(RemediationAction.ROLLBACK_DEPLOYMENT, params("targetService", SERVICE)),
                Arguments.of(RemediationAction.CLEAR_CACHE, params("targetService", SERVICE)),
                Arguments.of(RemediationAction.NOTIFY_ONCALL, params("targetService", SERVICE)));
    }

    @ParameterizedTest
    @MethodSource("validParameters")
    void validParametersHaveNoProblem(RemediationAction action, Map<String, Object> parameters) {
        assertThat(action.problem(parameters, SERVICE)).isEmpty();
    }

    static Stream<Arguments> invalidParameters() {
        return Stream.of(
                Arguments.of(RemediationAction.SCALE_UP, params("targetService", SERVICE, "replicas", 0),
                        "parameters.replicas must be between 1 and 10"),
                Arguments.of(RemediationAction.SCALE_UP, params("targetService", SERVICE, "replicas", 11),
                        "parameters.replicas must be between 1 and 10"),
                Arguments.of(RemediationAction.SCALE_UP,
                        params("targetService", SERVICE, "replicas", new BigInteger("99999999999999999999")),
                        "parameters.replicas must be between 1 and 10"),
                Arguments.of(RemediationAction.SCALE_UP, params("targetService", SERVICE, "replicas", "3"),
                        "parameters.replicas must be an integer"),
                Arguments.of(RemediationAction.SCALE_UP, params("targetService", SERVICE, "replicas", 3.0),
                        "parameters.replicas must be an integer"),
                Arguments.of(RemediationAction.SCALE_UP, params("targetService", SERVICE, "replicas", true),
                        "parameters.replicas must be an integer"),
                Arguments.of(RemediationAction.SCALE_UP, params("targetService", SERVICE),
                        "parameters is missing replicas"),
                Arguments.of(RemediationAction.RESTART_SERVICE, params(), "parameters is missing targetService"),
                Arguments.of(RemediationAction.RESTART_SERVICE, params("targetService", "payments"),
                        "parameters.targetService must equal the incident's serviceName"),
                Arguments.of(RemediationAction.RESTART_SERVICE, params("targetService", List.of(SERVICE)),
                        "parameters.targetService must equal the incident's serviceName"),
                Arguments.of(RemediationAction.CLEAR_CACHE, params("targetService", SERVICE, "command", "rm -rf /"),
                        "parameters has 1 key(s) not allowed for CLEAR_CACHE"),
                Arguments.of(RemediationAction.NOTIFY_ONCALL, null, "parameters must be an object"));
    }

    @ParameterizedTest
    @MethodSource("invalidParameters")
    void invalidParametersAreReported(RemediationAction action, Map<String, Object> parameters, String problem) {
        assertThat(action.problem(parameters, SERVICE)).contains(problem);
    }

    @Test
    void unknownIncidentServiceNeverMatches() {
        assertThat(RemediationAction.RESTART_SERVICE.problem(params("targetService", SERVICE), null))
                .contains("parameters.targetService must equal the incident's serviceName");
    }
}
