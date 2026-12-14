package com.incidentplatform.core.security;

import static org.assertj.core.api.Assertions.assertThat;

import java.io.ByteArrayOutputStream;
import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

/** Usage errors are reported before any Spring context or database is involved (exit code 2). */
class TokenCliTest {

    @ParameterizedTest
    @ValueSource(strings = {
        "create-token",
        "create-token --user alice",
        "create-token --user alice --role VIEWER",
        "create-token --user alice --role ROOT --name x",
        "create-token --user alice --role VIEWER --name x --expires-days soon",
        "create-token --user alice --role VIEWER --name x --token ipt_given",
        "create-token --user alice --user bob --role VIEWER --name x",
        "create-token --user",
        "create-token alice",
        "revoke-token",
        "revoke-token --prefix",
        "list-tokens --all yes",
        "delete-token --prefix ipt_abcd"})
    void usageErrorsExitWith2(String commandLine) {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        ByteArrayOutputStream err = new ByteArrayOutputStream();

        // A class that is not an application: had a context been started, the run would fail differently.
        int code = TokenCli.run(commandLine.split(" "), new PrintStream(out, true, StandardCharsets.UTF_8),
                new PrintStream(err, true, StandardCharsets.UTF_8), Object.class);

        assertThat(code).isEqualTo(TokenCli.USAGE);
        assertThat(out.toString(StandardCharsets.UTF_8)).isEmpty();
        assertThat(err.toString(StandardCharsets.UTF_8)).startsWith("error: ").contains("Usage:");
    }

    @ParameterizedTest
    @ValueSource(strings = {"create-token", "revoke-token", "list-tokens"})
    void recognisesOnlyItsCommands(String command) {
        assertThat(TokenCli.isCommand(command)).isTrue();
        assertThat(TokenCli.isCommand("--server.port=8080")).isFalse();
        assertThat(TokenCli.isCommand(null)).isFalse();
    }
}
