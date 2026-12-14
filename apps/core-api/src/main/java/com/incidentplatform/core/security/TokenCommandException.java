package com.incidentplatform.core.security;

/** A token command cannot be carried out as asked (bad argument, unknown prefix, inactive user, ...). */
public class TokenCommandException extends RuntimeException {

    public TokenCommandException(String message) {
        super(message);
    }
}
