package com.incidentplatform.core.security;

import static org.assertj.core.api.Assertions.assertThat;

import java.time.Instant;
import java.util.HashSet;
import java.util.Set;
import org.junit.jupiter.api.Test;

class ApiTokensTest {

    @Test
    void tokensArePrefixedBase64UrlOf32RandomBytes() {
        Set<String> seen = new HashSet<>();
        for (int i = 0; i < 1000; i++) {
            String token = ApiTokens.generate();
            assertThat(token).matches("ipt_[A-Za-z0-9_-]{43}");  // 32 bytes -> 43 base64url chars, no padding
            assertThat(seen.add(token)).isTrue();
        }
    }

    @Test
    void hashIsLowercaseHexSha256() {
        // FIPS 180-2 test vector for "abc".
        assertThat(ApiTokens.hash("abc"))
                .isEqualTo("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
        String token = ApiTokens.generate();
        assertThat(ApiTokens.hash(token)).matches("[0-9a-f]{64}").isEqualTo(ApiTokens.hash(token));
    }

    @Test
    void prefixIsTheFirstEightCharacters() {
        String token = ApiTokens.generate();
        assertThat(ApiTokens.prefixOf(token)).hasSize(8).startsWith("ipt_").isEqualTo(token.substring(0, 8));
    }

    @Test
    void onlyTokenShapedValuesAreLookedUp() {
        assertThat(ApiTokens.looksLikeToken(ApiTokens.generate())).isTrue();
        assertThat(ApiTokens.looksLikeToken(null)).isFalse();
        assertThat(ApiTokens.looksLikeToken("")).isFalse();
        assertThat(ApiTokens.looksLikeToken("ipt_abcd")).isFalse();
        assertThat(ApiTokens.looksLikeToken("xyz_" + "a".repeat(43))).isFalse();
        assertThat(ApiTokens.looksLikeToken("ipt_" + "a".repeat(500))).isFalse();
    }

    @Test
    void lastUsedIsTouchedOnlyWhenUnsetOrAMinuteOld() {
        Instant now = Instant.parse("2026-12-14T10:00:00Z");
        assertThat(DatabaseApiTokenAuthenticator.needsTouch(null, now)).isTrue();
        assertThat(DatabaseApiTokenAuthenticator.needsTouch(now, now)).isFalse();
        assertThat(DatabaseApiTokenAuthenticator.needsTouch(now.minusSeconds(59), now)).isFalse();
        assertThat(DatabaseApiTokenAuthenticator.needsTouch(now.minusSeconds(60), now)).isTrue();
        assertThat(DatabaseApiTokenAuthenticator.needsTouch(now.minusSeconds(3600), now)).isTrue();
    }

    @Test
    void roleHierarchyGrantsEveryRoleBelow() {
        assertThat(ApiRole.ADMIN.authorities()).extracting(Object::toString)
                .containsExactly("ROLE_ADMIN", "ROLE_APPROVER", "ROLE_VIEWER");
        assertThat(ApiRole.APPROVER.authorities()).extracting(Object::toString)
                .containsExactly("ROLE_APPROVER", "ROLE_VIEWER");
        assertThat(ApiRole.VIEWER.authorities()).extracting(Object::toString).containsExactly("ROLE_VIEWER");
        assertThat(ApiRole.INGEST.authorities()).extracting(Object::toString).containsExactly("ROLE_INGEST");
        assertThat(ApiRole.parse(" approver ")).contains(ApiRole.APPROVER);
        assertThat(ApiRole.parse("root")).isEmpty();
    }
}
