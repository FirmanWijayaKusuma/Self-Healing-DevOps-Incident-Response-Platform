package com.incidentplatform.core.outbox;

import java.util.Map;

/** Appends one entry to an event stream. */
public interface EventStreamPublisher {

    /**
     * Publishes synchronously and returns the broker-assigned entry id once the broker has
     * acknowledged the write. Throws if the write was not acknowledged.
     */
    String publish(String streamKey, Map<String, String> fields);
}
