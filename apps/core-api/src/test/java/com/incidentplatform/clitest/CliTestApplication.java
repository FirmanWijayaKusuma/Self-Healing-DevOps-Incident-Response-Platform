package com.incidentplatform.clitest;

import com.incidentplatform.core.CoreApiApplication;
import org.springframework.boot.SpringBootConfiguration;
import org.springframework.boot.autoconfigure.EnableAutoConfiguration;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.context.annotation.ComponentScan;
import org.springframework.context.annotation.FilterType;

/**
 * {@link CoreApiApplication} as the token CLI sees it, for tests: the same scan and auto-configuration, minus the
 * {@code @TestConfiguration} classes on the test classpath. A plain {@code SpringApplication} has no test exclude
 * filter, so it would otherwise start Testcontainers and fake beans inside the CLI context. Kept in its own
 * package, outside the scan of com.incidentplatform.core and the {@code @SpringBootTest} configuration search.
 */
@SpringBootConfiguration
@EnableAutoConfiguration
@ComponentScan(basePackageClasses = CoreApiApplication.class,
        excludeFilters = @ComponentScan.Filter(type = FilterType.ANNOTATION, classes = TestConfiguration.class))
public class CliTestApplication {
}
