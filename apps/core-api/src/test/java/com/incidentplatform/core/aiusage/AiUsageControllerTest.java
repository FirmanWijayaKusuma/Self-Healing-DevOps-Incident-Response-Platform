package com.incidentplatform.core.aiusage;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.security.WebMvcTestSecurity;
import java.math.BigDecimal;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.mockito.ArgumentCaptor;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.boot.webmvc.test.autoconfigure.WebMvcTest;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Import;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

@WebMvcTest(AiUsageController.class)
@Import({AiUsageControllerTest.FixedClock.class, WebMvcTestSecurity.class})
class AiUsageControllerTest {

    static final Instant NOW = Instant.parse("2026-12-11T12:00:00Z");

    @TestConfiguration(proxyBeanMethods = false)
    static class FixedClock {
        @Bean
        Clock clock() {
            return Clock.fixed(NOW, ZoneOffset.UTC);
        }
    }

    @Autowired
    private MockMvc mockMvc;

    @MockitoBean
    private AiUsageService service;

    private static AiUsageSummary summary(UsageWindow window) {
        Map<String, Long> outcomes = Map.of("SUCCESS", 2L, "INVALID_OUTPUT", 1L, "HTTP_ERROR", 0L, "TIMEOUT", 0L);
        AiUsageSummary.Tokens tokens = new AiUsageSummary.Tokens(2400, 2000, 600, 3000);
        AiUsageSummary.Latency latency = new AiUsageSummary.Latency(1200.0, 1900.5);
        return new AiUsageSummary(window.from(), window.to(), 3, outcomes, tokens, latency,
                new BigDecimal("0.000420"), 2,
                List.of(new AiUsageSummary.ModelUsage("deepseek", "deepseek-flash", 3, outcomes, tokens, latency,
                        new BigDecimal("0.000420"))));
    }

    @Test
    void defaultsToTheLast24Hours() throws Exception {
        when(service.summarize(any())).thenAnswer(inv -> summary(inv.getArgument(0)));

        mockMvc.perform(get("/api/v1/ai-usage/summary"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.from").value("2026-12-10T12:00:00Z"))
                .andExpect(jsonPath("$.to").value("2026-12-11T12:00:00Z"))
                .andExpect(jsonPath("$.totalRequests").value(3))
                .andExpect(jsonPath("$.requestsByOutcome.SUCCESS").value(2))
                .andExpect(jsonPath("$.tokens.cachedPrompt").value(2000))
                .andExpect(jsonPath("$.latencyMs.p95").value(1900.5))
                .andExpect(jsonPath("$.estimatedCostUsd").value(0.00042))
                .andExpect(jsonPath("$.byModel[0].provider").value("deepseek"))
                .andExpect(jsonPath("$.byModel[0].model").value("deepseek-flash"));
    }

    @Test
    void passesTheRequestedWindow() throws Exception {
        when(service.summarize(any())).thenAnswer(inv -> summary(inv.getArgument(0)));

        mockMvc.perform(get("/api/v1/ai-usage/summary")
                        .param("from", "2026-12-01T00:00:00Z")
                        .param("to", "2026-12-02T07:00:00+07:00"))
                .andExpect(status().isOk());

        ArgumentCaptor<UsageWindow> window = ArgumentCaptor.forClass(UsageWindow.class);
        verify(service).summarize(window.capture());
        assertThat(window.getValue()).isEqualTo(new UsageWindow(
                Instant.parse("2026-12-01T00:00:00Z"), Instant.parse("2026-12-02T00:00:00Z")));
    }

    @Test
    void onlyFromMeansUntilNow() throws Exception {
        when(service.summarize(any())).thenAnswer(inv -> summary(inv.getArgument(0)));

        mockMvc.perform(get("/api/v1/ai-usage/summary").param("from", "2026-12-05T00:00:00Z"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.to").value("2026-12-11T12:00:00Z"));
    }

    @ParameterizedTest
    @CsvSource(delimiter = '|', value = {
            "yesterday             | 2026-12-11T00:00:00Z | ISO-8601",
            "2026-12-10            | 2026-12-11T00:00:00Z | ISO-8601",
            "2026-12-10T00:00:00   | 2026-12-11T00:00:00Z | ISO-8601",
            "2026-12-11T00:00:00Z  | 2026-12-10T00:00:00Z | before",
            "2026-12-10T00:00:00Z  | 2026-12-10T00:00:00Z | before",
            "2026-11-01T00:00:00Z  | 2026-12-11T00:00:00Z | 31 days",
    })
    void invalidParametersAreRejectedWith400(String from, String to, String detail) throws Exception {
        mockMvc.perform(get("/api/v1/ai-usage/summary").param("from", from).param("to", to))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.title").value("Invalid time range"))
                .andExpect(jsonPath("$.detail").value(org.hamcrest.Matchers.containsString(detail)));
        verify(service, never()).summarize(any());
    }

    @Test
    void exactly31DaysIsAllowed() throws Exception {
        when(service.summarize(any())).thenAnswer(inv -> summary(inv.getArgument(0)));
        mockMvc.perform(get("/api/v1/ai-usage/summary")
                        .param("from", "2026-11-10T00:00:00Z").param("to", "2026-12-11T00:00:00Z"))
                .andExpect(status().isOk());
    }

    @Test
    void invalidToAloneIsRejected() throws Exception {
        mockMvc.perform(get("/api/v1/ai-usage/summary").param("to", "not-a-time"))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.detail").value(org.hamcrest.Matchers.containsString("'to'")));
    }
}
