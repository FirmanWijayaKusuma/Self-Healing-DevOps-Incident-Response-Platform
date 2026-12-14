package com.incidentplatform.core;

import com.incidentplatform.core.security.TestApiTokens;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.boot.testcontainers.service.connection.ServiceConnection;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Import;
import org.testcontainers.containers.GenericContainer;
import org.testcontainers.postgresql.PostgreSQLContainer;

/**
 * PostgreSQL and Redis for integration tests, wired through {@code @ServiceConnection}. Images match
 * infra/docker-compose.yml. Containers live as long as the cached Spring context. {@link TestApiTokens} makes the
 * auto-configured MockMvc send an ADMIN API token by default.
 */
@TestConfiguration(proxyBeanMethods = false)
@Import(TestApiTokens.class)
public class TestcontainersConfiguration {

    @Bean
    @ServiceConnection
    PostgreSQLContainer postgres() {
        return new PostgreSQLContainer("postgres:17-alpine");
    }

    @Bean
    @ServiceConnection(name = "redis")
    GenericContainer<?> redis() {
        return new GenericContainer<>("redis:8-alpine").withExposedPorts(6379);
    }
}
