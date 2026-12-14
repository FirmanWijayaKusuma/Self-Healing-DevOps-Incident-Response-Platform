package com.incidentplatform.core.security;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;

import com.incidentplatform.clitest.CliTestApplication;
import com.incidentplatform.core.TestcontainersConfiguration;
import java.io.ByteArrayOutputStream;
import java.io.PrintStream;
import java.net.ServerSocket;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import javax.sql.DataSource;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.context.annotation.Import;
import org.springframework.http.HttpHeaders;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DriverManagerDataSource;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.web.context.WebApplicationContext;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.postgresql.PostgreSQLContainer;

/**
 * The token CLI ({@code create-token}, {@code revoke-token}, {@code list-tokens}) as {@code main} runs it: its own
 * Spring context without a web server, pointed at the test database. Tokens it creates are then used over HTTP.
 */
@SpringBootTest
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
class TokenCliIntegrationTest {

    private static final Pattern TOKEN = Pattern.compile("ipt_[A-Za-z0-9_-]{43}");

    @Autowired
    private WebApplicationContext context;

    @Autowired
    private DataSource dataSource;

    @Autowired
    private JdbcTemplate jdbc;

    private MockMvc mvc;

    record Result(int exitCode, String out, String err) {
    }

    @BeforeEach
    void setUp() {
        mvc = SecurityTestSupport.securedMockMvc(context);
    }

    private Result cli(String... args) throws Exception {
        return cli(SecurityTestSupport.cliDatabaseArgs(dataSource), args);
    }

    private static Result cli(String[] contextArgs, String... args) {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        ByteArrayOutputStream err = new ByteArrayOutputStream();
        int code = TokenCli.run(args, new PrintStream(out, true, StandardCharsets.UTF_8),
                new PrintStream(err, true, StandardCharsets.UTF_8), CliTestApplication.class, contextArgs);
        return new Result(code, out.toString(StandardCharsets.UTF_8), err.toString(StandardCharsets.UTF_8));
    }

    private static List<String> tokensIn(String text) {
        List<String> found = new ArrayList<>();
        Matcher matcher = TOKEN.matcher(text);
        while (matcher.find()) {
            found.add(matcher.group());
        }
        return found;
    }

    private int status(String token) throws Exception {
        return mvc.perform(get("/api/v1/ai-usage/summary").header(HttpHeaders.AUTHORIZATION, "Bearer " + token))
                .andReturn().getResponse().getStatus();
    }

    @Test
    void createPrintsTheTokenOnceAndStoresOnlyItsHash() throws Exception {
        Result created = cli("create-token", "--user", "Firman", "--role", "admin", "--name", "laptop",
                "--expires-days", "90");

        assertThat(created.exitCode()).as(created.err()).isZero();
        List<String> printed = tokensIn(created.out());
        assertThat(printed).hasSize(1);
        String token = printed.getFirst();
        assertThat(created.out().lines().findFirst()).contains(token);  // first line: just the token, to copy
        assertThat(created.out()).contains("for firman (ADMIN, user created)", "shown only this once");
        assertThat(created.err()).doesNotContain(token);

        Map<String, Object> row = jdbc.queryForMap("""
                SELECT t.token_hash, t.token_prefix, t.name, u.username, u.role,
                       t.expires_at BETWEEN now() + interval '89 days' AND now() + interval '91 days' AS expires_ok
                FROM api_tokens t JOIN api_users u ON u.id = t.user_id WHERE t.token_prefix = ?""",
                ApiTokens.prefixOf(token));
        assertThat(row).containsEntry("token_hash", ApiTokens.hash(token)).containsEntry("name", "laptop")
                .containsEntry("username", "firman").containsEntry("role", "ADMIN").containsEntry("expires_ok", true);
        // The plain token is in no column of any row of the tables the CLI writes.
        assertThat(jdbc.queryForObject("""
                SELECT (SELECT count(*) FROM api_tokens t WHERE t::text LIKE '%' || ? || '%')
                     + (SELECT count(*) FROM api_users u WHERE u::text LIKE '%' || ? || '%')
                     + (SELECT count(*) FROM audit_logs a WHERE a::text LIKE '%' || ? || '%')""",
                Long.class, token, token, token)).isZero();

        Map<String, Object> audit = jdbc.queryForMap("""
                SELECT entity_type, action, actor, incident_id, details->>'username' AS username,
                       details->>'prefix' AS prefix, details->>'role' AS role, (details->>'userCreated')::boolean AS uc
                FROM audit_logs WHERE entity_id = (SELECT id FROM api_tokens WHERE token_hash = ?)""",
                ApiTokens.hash(token));
        assertThat(audit).containsEntry("entity_type", "API_TOKEN").containsEntry("action", "TOKEN_CREATED")
                .containsEntry("actor", "cli").containsEntry("username", "firman")
                .containsEntry("prefix", ApiTokens.prefixOf(token)).containsEntry("role", "ADMIN")
                .containsEntry("uc", true);
        assertThat(audit.get("incident_id")).isNull();

        assertThat(status(token)).isEqualTo(200);
    }

    @Test
    void revokedTokenIs401() throws Exception {
        String token = tokensIn(cli("create-token", "--user", "cli-revoke", "--role", "VIEWER", "--name", "ci")
                .out()).getFirst();
        assertThat(status(token)).isEqualTo(200);

        Result revoked = cli("revoke-token", "--prefix", ApiTokens.prefixOf(token));

        assertThat(revoked.exitCode()).as(revoked.err()).isZero();
        assertThat(revoked.out()).contains("Revoked token " + ApiTokens.prefixOf(token)).doesNotContain(token);
        assertThat(status(token)).isEqualTo(401);
        assertThat(jdbc.queryForObject("""
                SELECT count(*) FROM audit_logs WHERE entity_type = 'API_TOKEN' AND action = 'TOKEN_REVOKED'
                  AND actor = 'cli' AND details->>'prefix' = ?""", Integer.class, ApiTokens.prefixOf(token)))
                .isEqualTo(1);

        Result again = cli("revoke-token", "--prefix", ApiTokens.prefixOf(token));
        assertThat(again.exitCode()).isEqualTo(TokenCli.REFUSED);
        assertThat(again.err()).contains("no active token with prefix");
    }

    @Test
    void listShowsPrefixesButNeverTokensOrHashes() throws Exception {
        String token = tokensIn(cli("create-token", "--user", "cli-list", "--role", "INGEST", "--name", "alertmanager")
                .out()).getFirst();
        cli("create-token", "--user", "cli-list", "--name", "second");  // existing user: --role may be omitted

        Result listed = cli("list-tokens");

        assertThat(listed.exitCode()).as(listed.err()).isZero();
        assertThat(listed.out()).contains("PREFIX", "LAST_USED", ApiTokens.prefixOf(token), "cli-list", "INGEST",
                "alertmanager", "second");
        assertThat(tokensIn(listed.out())).isEmpty();
        assertThat(listed.out()).doesNotContain(token, ApiTokens.hash(token));
        for (String hash : jdbc.queryForList("SELECT token_hash FROM api_tokens", String.class)) {
            assertThat(listed.out()).doesNotContain(hash);
        }
    }

    @Test
    void refusesWhatItCannotDoSafely() throws Exception {
        cli("create-token", "--user", "cli-role", "--role", "VIEWER", "--name", "one");

        Result otherRole = cli("create-token", "--user", "cli-role", "--role", "ADMIN", "--name", "two");
        assertThat(otherRole.exitCode()).isEqualTo(TokenCli.REFUSED);
        assertThat(otherRole.err()).contains("already exists with role VIEWER");

        Result missingRole = cli("create-token", "--user", "cli-new-user", "--name", "x");
        assertThat(missingRole.exitCode()).isEqualTo(TokenCli.REFUSED);
        assertThat(missingRole.err()).contains("--role is required");

        jdbc.update("UPDATE api_users SET active = false, updated_at = now() WHERE username = 'cli-role'");
        Result inactive = cli("create-token", "--user", "cli-role", "--name", "three");
        assertThat(inactive.exitCode()).isEqualTo(TokenCli.REFUSED);
        assertThat(inactive.err()).contains("inactive");

        Result badUser = cli("create-token", "--user", "no spaces!", "--role", "VIEWER", "--name", "x");
        assertThat(badUser.exitCode()).isEqualTo(TokenCli.REFUSED);

        Result badDays = cli("create-token", "--user", "cli-days", "--role", "VIEWER", "--name", "x",
                "--expires-days", "0");
        assertThat(badDays.exitCode()).isEqualTo(TokenCli.REFUSED);

        assertThat(jdbc.queryForObject("SELECT count(*) FROM api_users WHERE username IN ('cli-new-user', 'cli-days')",
                Integer.class)).isZero();
        assertThat(otherRole.out() + missingRole.out() + inactive.out() + badUser.out() + badDays.out())
                .doesNotContain("ipt_");
    }

    @Test
    void migratesAFreshDatabaseFirstAndStartsNoWebServer() throws Exception {
        try (PostgreSQLContainer fresh = new PostgreSQLContainer("postgres:17-alpine");
                ServerSocket busyPort = new ServerSocket(0)) {
            fresh.start();
            // If the CLI started a web server it would try to bind this port, which is taken, and fail.
            String[] args = {"--spring.datasource.url=" + fresh.getJdbcUrl(),
                    "--spring.datasource.username=" + fresh.getUsername(),
                    "--spring.datasource.password=" + fresh.getPassword(),
                    "--server.port=" + busyPort.getLocalPort()};

            Result listed = cli(args, "list-tokens");
            Result created = cli(args, "create-token", "--user", "first", "--role", "ADMIN", "--name", "bootstrap");

            assertThat(listed.exitCode()).as(listed.err()).isZero();
            assertThat(listed.out()).contains("(no tokens)");
            assertThat(created.exitCode()).as(created.err()).isZero();
            JdbcTemplate freshJdbc = new JdbcTemplate(new DriverManagerDataSource(fresh.getJdbcUrl(),
                    fresh.getUsername(), fresh.getPassword()));
            assertThat(freshJdbc.queryForObject(
                    "SELECT max(version::int) FROM flyway_schema_history WHERE success", Integer.class))
                    .isGreaterThanOrEqualTo(7);
            assertThat(freshJdbc.queryForObject("SELECT count(*) FROM api_tokens", Integer.class)).isEqualTo(1);
        }
    }
}
