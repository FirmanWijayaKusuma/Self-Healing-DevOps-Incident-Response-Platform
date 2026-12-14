package com.incidentplatform.core.remediation;

/** An approve/reject body still carries {@code actor}; the actor now comes from the API token. */
public class ActorInRequestBodyException extends RuntimeException {

    public ActorInRequestBodyException() {
        super("actor is derived from the API token; remove it from the request body");
    }
}
