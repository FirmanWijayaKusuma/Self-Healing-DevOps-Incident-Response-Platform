package com.incidentplatform.core.investigation;

import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.incident.IncidentNotFoundException;
import com.incidentplatform.core.security.WebMvcTestSecurity;
import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.WebMvcTest;
import org.springframework.context.annotation.Import;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

@WebMvcTest(InvestigationController.class)
@Import(WebMvcTestSecurity.class)
class InvestigationControllerTest {

    @Autowired
    private MockMvc mockMvc;

    @MockitoBean
    private InvestigationService service;

    @Test
    void returnsInvestigationOfIncident() throws Exception {
        UUID incidentId = UUID.randomUUID();
        Investigation investigation = investigation(incidentId);
        when(service.getForIncident(incidentId)).thenReturn(investigation);

        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", incidentId))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.id").value(investigation.getId().toString()))
                .andExpect(jsonPath("$.incidentId").value(incidentId.toString()))
                .andExpect(jsonPath("$.eventId").value(investigation.getEventId().toString()))
                .andExpect(jsonPath("$.status").value("COMPLETED"))
                .andExpect(jsonPath("$.summary").value("P2 latency incident"))
                .andExpect(jsonPath("$.rootCause").isEmpty())
                .andExpect(jsonPath("$.confidence").value(0.5))
                .andExpect(jsonPath("$.recommendedActions[0]").value("Review latency dashboards"))
                .andExpect(jsonPath("$.priority").value("P2"))
                .andExpect(jsonPath("$.category").value("latency"))
                .andExpect(jsonPath("$.processorVersion").value("deterministic-placeholder-v1"))
                .andExpect(jsonPath("$.createdAt").value("2026-12-07T10:00:00Z"))
                .andExpect(jsonPath("$.updatedAt").value("2026-12-07T10:00:00Z"));
    }

    @Test
    void returnsTheEvidenceOrNull() throws Exception {
        UUID incidentId = UUID.randomUUID();
        Investigation investigation = investigation(incidentId);
        when(service.getForIncident(incidentId)).thenReturn(investigation);

        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", incidentId))
                .andExpect(jsonPath("$.length()").value(14))
                .andExpect(jsonPath("$.evidence").value((Object) null));

        when(investigation.getEvidence()).thenReturn(
                Map.of("topErrorTypes", List.of(Map.of("errorType", "db_timeout", "ratePerSecond", 2.31))));
        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", incidentId))
                .andExpect(jsonPath("$.evidence.topErrorTypes[0].errorType").value("db_timeout"))
                .andExpect(jsonPath("$.evidence.topErrorTypes[0].ratePerSecond").value(2.31));
    }

    @Test
    void returns404ProblemWhenInvestigationNotReady() throws Exception {
        UUID incidentId = UUID.randomUUID();
        when(service.getForIncident(incidentId)).thenThrow(new InvestigationNotFoundException(incidentId));

        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", incidentId))
                .andExpect(status().isNotFound())
                .andExpect(header().string("Content-Type", MediaType.APPLICATION_PROBLEM_JSON_VALUE))
                .andExpect(jsonPath("$.title").value("Investigation not found"))
                .andExpect(jsonPath("$.detail").value("Incident " + incidentId + " has no investigation yet"));
    }

    @Test
    void returns404ProblemForUnknownIncident() throws Exception {
        UUID incidentId = UUID.randomUUID();
        when(service.getForIncident(incidentId)).thenThrow(new IncidentNotFoundException(incidentId));

        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", incidentId))
                .andExpect(status().isNotFound())
                .andExpect(header().string("Content-Type", MediaType.APPLICATION_PROBLEM_JSON_VALUE))
                .andExpect(jsonPath("$.title").value("Incident not found"));
    }

    @Test
    void rejectsMalformedIncidentId() throws Exception {
        mockMvc.perform(get("/api/v1/incidents/not-a-uuid/investigation"))
                .andExpect(status().isBadRequest());
    }

    private static Investigation investigation(UUID incidentId) {
        Investigation investigation = mock(Investigation.class);
        Instant at = Instant.parse("2026-12-07T10:00:00Z");
        when(investigation.getId()).thenReturn(UUID.randomUUID());
        when(investigation.getIncidentId()).thenReturn(incidentId);
        when(investigation.getEventId()).thenReturn(UUID.randomUUID());
        when(investigation.getStatus()).thenReturn(InvestigationStatus.COMPLETED);
        when(investigation.getSummary()).thenReturn("P2 latency incident");
        when(investigation.getConfidence()).thenReturn(new BigDecimal("0.500"));
        when(investigation.getRecommendedActions()).thenReturn(List.of("Review latency dashboards"));
        when(investigation.getPriority()).thenReturn("P2");
        when(investigation.getCategory()).thenReturn("latency");
        when(investigation.getProcessorVersion()).thenReturn("deterministic-placeholder-v1");
        when(investigation.getEvidence()).thenReturn(null); // a Mockito mock would return an empty map
        when(investigation.getCreatedAt()).thenReturn(at);
        when(investigation.getUpdatedAt()).thenReturn(at);
        return investigation;
    }
}
