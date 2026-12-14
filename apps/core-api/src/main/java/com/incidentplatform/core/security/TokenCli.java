package com.incidentplatform.core.security;

import java.io.PrintStream;
import java.time.Instant;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.WebApplicationType;
import org.springframework.context.ConfigurableApplicationContext;

/**
 * Token management from the core-api jar, without a web server:
 *
 * <pre>
 * java -jar core-api.jar create-token --user firman --role ADMIN --name laptop [--expires-days 90]
 * java -jar core-api.jar revoke-token --prefix ipt_abcd
 * java -jar core-api.jar list-tokens
 * </pre>
 *
 * The command starts a Spring context with {@link WebApplicationType#NONE} (so Flyway migrates first), with the
 * outbox poller off and logging at WARN, runs the command, closes the context and returns an exit code: 0 done,
 * 1 refused (e.g. unknown prefix), 2 usage error. The plain token is printed once, to {@code out}, and nowhere
 * else (never logged). Audit rows use the actor {@value #AUDIT_ACTOR}.
 */
public final class TokenCli {

    public static final String CREATE = "create-token";
    public static final String REVOKE = "revoke-token";
    public static final String LIST = "list-tokens";
    public static final String AUDIT_ACTOR = "cli";
    static final int OK = 0;
    static final int REFUSED = 1;
    static final int USAGE = 2;

    /** Arguments always passed to the CLI context (command-line arguments override application.yml and env). */
    static final List<String> CONTEXT_ARGS = List.of(
            "--spring.main.banner-mode=off",
            "--spring.main.web-application-type=none",
            "--incident-platform.outbox.publisher.enabled=false",
            "--logging.level.root=WARN");

    private static final Set<String> COMMANDS = Set.of(CREATE, REVOKE, LIST);
    private static final DateTimeFormatter TIME = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm'Z'")
            .withZone(ZoneOffset.UTC);
    private static final String USAGE_TEXT = """
            Usage:
              create-token --user <username> --role <VIEWER|INGEST|APPROVER|ADMIN> --name <name> [--expires-days <1..3650>]
                (--role may be omitted for an existing user; it must match the user's role when given)
              revoke-token --prefix <ipt_xxxx>
              list-tokens""";

    private TokenCli() {
    }

    public static boolean isCommand(String arg) {
        return arg != null && COMMANDS.contains(arg);
    }

    /**
     * Runs one command. {@code args[0]} is the command; {@code contextArgs} are extra Spring arguments (tests pass
     * the datasource here).
     */
    public static int run(String[] args, PrintStream out, PrintStream err, Class<?> application,
            String... contextArgs) {
        Command command;
        try {
            command = Command.parse(args);
        } catch (TokenCommandException ex) {
            err.println("error: " + ex.getMessage());
            err.println(USAGE_TEXT);
            return USAGE;
        }
        List<String> springArgs = new ArrayList<>(CONTEXT_ARGS);
        springArgs.addAll(List.of(contextArgs));
        SpringApplication app = new SpringApplication(application);
        app.setWebApplicationType(WebApplicationType.NONE);
        try (ConfigurableApplicationContext context = app.run(springArgs.toArray(String[]::new))) {
            return command.execute(context.getBean(ApiTokenService.class), out);
        } catch (TokenCommandException ex) {
            err.println("error: " + ex.getMessage());
            return REFUSED;
        }
    }

    private record Command(String name, Map<String, String> options) {

        static Command parse(String[] args) {
            if (args.length == 0 || !isCommand(args[0])) {
                throw new TokenCommandException("unknown command");
            }
            String name = args[0];
            Set<String> allowed = switch (name) {
                case CREATE -> Set.of("user", "role", "name", "expires-days");
                case REVOKE -> Set.of("prefix");
                default -> Set.of();
            };
            Map<String, String> options = new HashMap<>();
            for (int i = 1; i < args.length; i++) {
                String arg = args[i];
                if (!arg.startsWith("--")) {
                    throw new TokenCommandException("unexpected argument " + arg);
                }
                String key = arg.substring(2);
                String value;
                int equals = key.indexOf('=');
                if (equals >= 0) {
                    value = key.substring(equals + 1);
                    key = key.substring(0, equals);
                } else if (i + 1 < args.length) {
                    value = args[++i];
                } else {
                    throw new TokenCommandException("--" + key + " needs a value");
                }
                if (!allowed.contains(key)) {
                    throw new TokenCommandException("unknown option --" + key + " for " + name);
                }
                if (options.put(key, value) != null) {
                    throw new TokenCommandException("--" + key + " given twice");
                }
            }
            switch (name) {
                case CREATE -> {
                    require(options, "user");
                    require(options, "name");
                    String role = options.get("role");
                    if (role != null && ApiRole.parse(role).isEmpty()) {
                        throw new TokenCommandException("--role must be one of VIEWER, INGEST, APPROVER, ADMIN");
                    }
                    String days = options.get("expires-days");
                    if (days != null) {
                        try {
                            Integer.parseInt(days.strip());
                        } catch (NumberFormatException ex) {
                            throw new TokenCommandException("--expires-days must be a whole number of days");
                        }
                    }
                }
                case REVOKE -> require(options, "prefix");
                default -> {
                }
            }
            return new Command(name, options);
        }

        private static void require(Map<String, String> options, String key) {
            if (options.get(key) == null || options.get(key).isBlank()) {
                throw new TokenCommandException("--" + key + " is required");
            }
        }

        int execute(ApiTokenService tokens, PrintStream out) {
            switch (name) {
                case CREATE -> {
                    String days = options.get("expires-days");
                    ApiTokenService.CreatedToken created = tokens.create(options.get("user"),
                            ApiRole.parse(options.get("role")).orElse(null), options.get("name"),
                            days == null ? null : Integer.valueOf(days.strip()), AUDIT_ACTOR);
                    out.println(created.token());
                    out.println();
                    out.println("Token " + created.prefix() + " for " + created.username() + " (" + created.role()
                            + (created.userCreated() ? ", user created" : "") + "), expires "
                            + format(created.expiresAt(), "never") + ".");
                    out.println("Store it now: it is shown only this once and cannot be recovered.");
                }
                case REVOKE -> {
                    ApiTokenService.RevokedToken revoked = tokens.revoke(options.get("prefix"), AUDIT_ACTOR);
                    out.println("Revoked token " + revoked.prefix() + " (" + revoked.name() + ") of "
                            + revoked.username() + ".");
                }
                default -> printList(tokens.list(), out);
            }
            return OK;
        }

        private static void printList(List<ApiTokenService.TokenSummary> rows, PrintStream out) {
            String format = "%-9s %-20s %-9s %-24s %-18s %-18s %-18s %-18s%n";
            out.printf(format, "PREFIX", "USER", "ROLE", "NAME", "CREATED", "EXPIRES", "REVOKED", "LAST_USED");
            for (ApiTokenService.TokenSummary row : rows) {
                out.printf(format, row.prefix(), row.username() + (row.userActive() ? "" : " (inactive)"),
                        row.role(), row.name(), format(row.createdAt(), "-"), format(row.expiresAt(), "never"),
                        format(row.revokedAt(), "-"), format(row.lastUsedAt(), "never"));
            }
            if (rows.isEmpty()) {
                out.println("(no tokens)");
            }
        }

        private static String format(Instant instant, String absent) {
            return instant == null ? absent : TIME.format(instant);
        }
    }
}
