package com.incidentplatform.core.security;

import com.zaxxer.hikari.HikariDataSource;
import jakarta.servlet.Filter;
import java.sql.SQLException;
import java.util.List;
import javax.sql.DataSource;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import org.springframework.web.context.WebApplicationContext;

/** Helpers for tests that must control the Authorization header themselves (no default ADMIN token). */
final class SecurityTestSupport {

    private SecurityTestSupport() {
    }

    /** MockMvc with the real security filter chain and no default header: a request without a token is anonymous. */
    static MockMvc securedMockMvc(WebApplicationContext context) {
        Filter security = context.getBean("springSecurityFilterChain", Filter.class);
        return MockMvcBuilders.webAppContextSetup(context).addFilters(security).build();
    }

    /** Spring arguments that point the token CLI at the test's database. */
    static String[] cliDatabaseArgs(DataSource dataSource) throws SQLException {
        HikariDataSource hikari = dataSource.unwrap(HikariDataSource.class);
        return List.of("--spring.datasource.url=" + hikari.getJdbcUrl(),
                "--spring.datasource.username=" + hikari.getUsername(),
                "--spring.datasource.password=" + hikari.getPassword()).toArray(String[]::new);
    }
}
