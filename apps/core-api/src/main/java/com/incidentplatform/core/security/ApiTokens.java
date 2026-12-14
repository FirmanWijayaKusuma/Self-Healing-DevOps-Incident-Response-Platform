package com.incidentplatform.core.security;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.security.SecureRandom;
import java.util.Base64;
import java.util.HexFormat;

/**
 * Token format and hashing. A token is {@code ipt_} + 32 random bytes from {@link SecureRandom}, base64url
 * without padding (47 characters). Only {@link #hash} is stored; with 256 bits of entropy a single SHA-256 is
 * enough (brute force is not feasible, so a slow password hash would only cost latency on every request).
 */
public final class ApiTokens {

    public static final String PREFIX = "ipt_";
    public static final int PREFIX_LENGTH = 8;
    static final int RANDOM_BYTES = 32;
    /** Longest header value examined; anything longer cannot be a token and is rejected without hashing. */
    static final int MAX_TOKEN_LENGTH = 200;

    private static final SecureRandom RANDOM = new SecureRandom();

    private ApiTokens() {
    }

    public static String generate() {
        byte[] bytes = new byte[RANDOM_BYTES];
        RANDOM.nextBytes(bytes);
        return PREFIX + Base64.getUrlEncoder().withoutPadding().encodeToString(bytes);
    }

    /** Lowercase hex SHA-256 of the token's UTF-8 bytes (api_tokens.token_hash). */
    public static String hash(String token) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            return HexFormat.of().formatHex(digest.digest(token.getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException ex) {
            throw new IllegalStateException("SHA-256 is not available", ex);
        }
    }

    /** The first 8 characters ({@code ipt_} + 4), stored to identify a token in list/revoke. */
    public static String prefixOf(String token) {
        return token.substring(0, PREFIX_LENGTH);
    }

    /** Cheap shape check before any database lookup. */
    static boolean looksLikeToken(String value) {
        return value != null && value.length() > PREFIX_LENGTH && value.length() <= MAX_TOKEN_LENGTH
                && value.startsWith(PREFIX);
    }
}
