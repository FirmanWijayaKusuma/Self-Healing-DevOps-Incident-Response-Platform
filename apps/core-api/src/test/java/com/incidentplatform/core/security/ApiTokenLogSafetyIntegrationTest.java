package com.incidentplatform.core.security;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.clitest.CliTestApplication;
import com.incidentplatform.core.TestcontainersConfiguration;
import java.io.ByteArrayOutputStream;
import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import javax.sql.DataSource;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.boot.test.system.OutputCaptureExtension;
import org.springframework.context.annotation.Import;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.web.context.WebApplicationContext;
import org.testcontainers.junit.jupiter.Testcontainers;

/**
 * No token and no Authorization header in the logs, for accepted and refused requests and for the CLI, with the
 * security, web and JDBC loggers turned up to DEBUG/TRACE so that anything that could log a header would.
 */
@SpringBootTest(properties = {
        "logging.level.org.springframework.security=TRACE",
        "logging.level.org.springframework.web=TRACE",
        "logging.level.org.springframework.jdbc.core=TRACE",
        "logging.level.com.incidentplatform=TRACE"})
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
@ExtendWith(OutputCaptureExtension.class)
class ApiTokenLogSafetyIntegrationTest {

    @Autowired
    private WebApplicationContext context;

    @Autowired
    private ApiTokenService service;

    @Autowired
    private DataSource dataSource;

    @Test
    void tokensNeverReachTheLogs(CapturedOutput output) throws Exception {
        MockMvc mvc = SecurityTestSupport.securedMockMvc(context);
        String viewer = service.create("log-viewer", ApiRole.VIEWER, "logs", null, "test").token();
        String approver = service.create("log-approver", ApiRole.APPROVER, "logs", null, "test").token();
        String revoked = service.create("log-revoked", ApiRole.ADMIN, "logs", null, "test").token();
        service.revoke(ApiTokens.prefixOf(revoked), "test");
        String unknown = ApiTokens.generate();

        // Accepted (200), refused for the role (403), unknown and revoked tokens (401), refused body (400).
        mvc.perform(get("/api/v1/ai-usage/summary").header(HttpHeaders.AUTHORIZATION, "Bearer " + viewer))
                .andExpect(status().isOk());
        mvc.perform(post("/api/v1/incidents").header(HttpHeaders.AUTHORIZATION, "Bearer " + viewer)
                        .contentType(MediaType.APPLICATION_JSON).content("{}"))
                .andExpect(status().isForbidden());
        mvc.perform(get("/api/v1/ai-usage/summary").header(HttpHeaders.AUTHORIZATION, "Bearer " + unknown))
                .andExpect(status().isUnauthorized());
        mvc.perform(get("/api/v1/ai-usage/summary").header(HttpHeaders.AUTHORIZATION, "Bearer " + revoked))
                .andExpect(status().isUnauthorized());
        mvc.perform(post("/api/v1/remediations/{id}/approve", "00000000-0000-0000-0000-000000000000")
                        .header(HttpHeaders.AUTHORIZATION, "Bearer " + approver)
                        .contentType(MediaType.APPLICATION_JSON).content("{\"actor\":\"x\"}"))
                .andExpect(status().isBadRequest());

        // The CLI prints its token to its own stdout only (here: a buffer), never to the log.
        ByteArrayOutputStream cliOut = new ByteArrayOutputStream();
        int code = TokenCli.run(new String[] {"create-token", "--user", "log-cli", "--role", "VIEWER", "--name", "x"},
                new PrintStream(cliOut, true, StandardCharsets.UTF_8), System.err, CliTestApplication.class,
                SecurityTestSupport.cliDatabaseArgs(dataSource));
        assertThat(code).isZero();
        String cliToken = cliOut.toString(StandardCharsets.UTF_8).lines().findFirst().orElseThrow();
        assertThat(cliToken).startsWith(ApiTokens.PREFIX);

        String logs = output.getAll();
        assertThat(logs).as("the loggers were really on").contains("Securing GET /api/v1/ai-usage/summary");
        List<String> secrets = new ArrayList<>(List.of(viewer, approver, revoked, unknown, cliToken));
        for (String secret : secrets) {
            assertThat(logs).doesNotContain(secret).doesNotContain(secret.substring(ApiTokens.PREFIX_LENGTH));
        }
        assertThat(logs).doesNotContain("Bearer ipt_").doesNotContainIgnoringCase("authorization: bearer");
    }
}
