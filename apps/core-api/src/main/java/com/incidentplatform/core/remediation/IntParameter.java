package com.incidentplatform.core.remediation;

import java.math.BigInteger;
import java.util.Optional;

/** An integer action parameter with an inclusive range. Booleans and decimals (3.0) are not integers. */
public record IntParameter(String name, int minimum, int maximum) {

    public Optional<String> problem(Object value) {
        long number;
        if (value instanceof Integer || value instanceof Long || value instanceof Short || value instanceof Byte) {
            number = ((Number) value).longValue();
        } else if (value instanceof BigInteger) {
            return Optional.of(outOfRange());
        } else {
            return Optional.of("parameters." + name + " must be an integer");
        }
        return number < minimum || number > maximum ? Optional.of(outOfRange()) : Optional.empty();
    }

    private String outOfRange() {
        return "parameters." + name + " must be between " + minimum + " and " + maximum;
    }
}
