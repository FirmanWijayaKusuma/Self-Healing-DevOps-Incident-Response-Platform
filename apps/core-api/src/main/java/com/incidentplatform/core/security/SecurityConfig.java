package com.incidentplatform.core.security;

import jakarta.servlet.DispatcherType;
import org.springframework.boot.autoconfigure.condition.ConditionalOnWebApplication;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.http.HttpMethod;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.config.annotation.web.configuration.EnableWebSecurity;
import org.springframework.security.config.annotation.web.configurers.AbstractHttpConfigurer;
import org.springframework.security.config.http.SessionCreationPolicy;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.security.web.authentication.AnonymousAuthenticationFilter;
import tools.jackson.databind.json.JsonMapper;

/**
 * Stateless bearer-token security (Task 006): no session, no CSRF (no cookies are used), no form login, no HTTP
 * basic. Access matrix (roles: ADMIN > APPROVER > VIEWER; INGEST separate, see {@link ApiRole}):
 *
 * <ul>
 *   <li>{@code GET /actuator/health/liveness}, {@code /readiness}: public (Docker healthcheck);</li>
 *   <li>{@code GET /actuator/health}: public, overall status only; components and details for ADMIN
 *       ({@code management.endpoint.health.show-components/show-details: when-authorized, roles: ADMIN});</li>
 *   <li>{@code POST /api/v1/incidents}: INGEST or ADMIN;</li>
 *   <li>{@code POST /api/v1/alerts/alertmanager}: INGEST or ADMIN (Alertmanager webhook, Task 008);</li>
 *   <li>{@code POST /api/v1/remediations/{id}/approve} and {@code /reject}: APPROVER (or ADMIN);</li>
 *   <li>{@code GET /api/v1/me}: every authenticated role, INGEST included (explicit exception);</li>
 *   <li>{@code GET /api/v1/**}: VIEWER (or APPROVER, ADMIN); INGEST may not read;</li>
 *   <li>everything else: denied (default deny).</li>
 * </ul>
 */
@Configuration(proxyBeanMethods = false)
@EnableWebSecurity
@ConditionalOnWebApplication(type = ConditionalOnWebApplication.Type.SERVLET)  // not in the token CLI (no web server)
public class SecurityConfig {

    @Bean
    SecurityFilterChain apiSecurity(HttpSecurity http, ApiTokenAuthenticator authenticator, JsonMapper json)
            throws Exception {
        SecurityProblems problems = new SecurityProblems(json);
        http
                .csrf(AbstractHttpConfigurer::disable)
                .formLogin(AbstractHttpConfigurer::disable)
                .httpBasic(AbstractHttpConfigurer::disable)
                .logout(AbstractHttpConfigurer::disable)
                .requestCache(AbstractHttpConfigurer::disable)
                .sessionManagement(session -> session.sessionCreationPolicy(SessionCreationPolicy.STATELESS))
                .exceptionHandling(errors -> errors.authenticationEntryPoint(problems).accessDeniedHandler(problems))
                .addFilterBefore(new ApiTokenAuthenticationFilter(authenticator, problems),
                        AnonymousAuthenticationFilter.class)
                .authorizeHttpRequests(requests -> requests
                        // Error dispatches render the original request's error; they must not turn into a 401.
                        .dispatcherTypeMatchers(DispatcherType.ERROR).permitAll()
                        .requestMatchers(HttpMethod.GET, "/actuator/health", "/actuator/health/liveness",
                                "/actuator/health/readiness").permitAll()
                        .requestMatchers(HttpMethod.POST, "/api/v1/incidents", "/api/v1/alerts/alertmanager").hasAnyRole(
                                ApiRole.INGEST.name(), ApiRole.ADMIN.name())
                        .requestMatchers(HttpMethod.POST, "/api/v1/remediations/*/approve",
                                "/api/v1/remediations/*/reject").hasRole(ApiRole.APPROVER.name())
                        // Exception to the GET rule below: every authenticated role (INGEST too) may ask who it is.
                        .requestMatchers(HttpMethod.GET, "/api/v1/me").authenticated()
                        .requestMatchers(HttpMethod.GET, "/api/v1/**").hasRole(ApiRole.VIEWER.name())
                        .anyRequest().denyAll());
        return http.build();
    }
}
