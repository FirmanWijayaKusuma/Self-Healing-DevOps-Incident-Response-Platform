package com.incidentplatform.core;

import com.incidentplatform.core.security.TokenCli;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;

@SpringBootApplication
public class CoreApiApplication {

    public static void main(String[] args) {
        // create-token / revoke-token / list-tokens: run the token CLI (no web server) and exit.
        if (args.length > 0 && TokenCli.isCommand(args[0])) {
            System.exit(TokenCli.run(args, System.out, System.err, CoreApiApplication.class));
        }
        SpringApplication.run(CoreApiApplication.class, args);
    }
}
