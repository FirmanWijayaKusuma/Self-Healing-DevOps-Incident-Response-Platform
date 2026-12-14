package com.incidentplatform.core.incident;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.security.WebMvcTestSecurity;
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

@WebMvcTest(IncidentController.class)
@Import(WebMvcTestSecurity.class)
class IncidentControllerTest {

    private static final String VALID_BODY = """
            {
              "source": "prometheus",
              "serviceName": "checkout-service",
              "severity": "CRITICAL",
              "title": "High error rate",
              "rawPayload": {"alertname": "HighErrorRate", "value": 0.27}
            }
            """;

    @Autowired
    private MockMvc mockMvc;

    @MockitoBean
    private IncidentService service;

    @MockitoBean
    private IncidentListQuery listQuery;

    @MockitoBean
    private IncidentAlertLookup alertLookup;

    @Test
    void listParsesItsParametersAndRejectsInvalidOnes() throws Exception {
        when(listQuery.find(any())).thenReturn(new IncidentPage(List.of(), null));

        mockMvc.perform(get("/api/v1/incidents").param("severity", "high").param("investigationStatus", "pending"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.items").isEmpty())
                .andExpect(jsonPath("$.nextCursor").isEmpty());
        verify(listQuery).find(new IncidentListQuery.Criteria(20, null, IncidentSeverity.HIGH, null,
                IncidentListQuery.InvestigationFilter.PENDING));

        mockMvc.perform(get("/api/v1/incidents").param("limit", "101"))
                .andExpect(status().isBadRequest())
                .andExpect(header().string("Content-Type", MediaType.APPLICATION_PROBLEM_JSON_VALUE))
                .andExpect(jsonPath("$.title").value("Invalid query"))
                .andExpect(jsonPath("$.detail").value("limit must be a whole number from 1 to 100"));
    }

    @Test
    void createReturns201WithLocationAndBody() throws Exception {
        Incident incident = Incident.open("prometheus", "checkout-service", IncidentSeverity.CRITICAL,
                "High error rate", Map.of("alertname", "HighErrorRate"), Instant.parse("2026-12-07T10:15:30Z"));
        when(service.create(any())).thenReturn(incident);

        mockMvc.perform(post("/api/v1/incidents").contentType(MediaType.APPLICATION_JSON).content(VALID_BODY))
                .andExpect(status().isCreated())
                .andExpect(header().string("Location", "http://localhost/api/v1/incidents/" + incident.getId()))
                .andExpect(jsonPath("$.id").value(incident.getId().toString()))
                .andExpect(jsonPath("$.status").value("OPEN"))
                .andExpect(jsonPath("$.severity").value("CRITICAL"))
                .andExpect(jsonPath("$.rawPayload.alertname").value("HighErrorRate"))
                .andExpect(jsonPath("$.createdAt").value("2026-12-07T10:15:30Z"));
    }

    @Test
    void createRejectsMissingRequiredFields() throws Exception {
        mockMvc.perform(post("/api/v1/incidents").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"source\": \" \", \"severity\": \"HIGH\"}"))
                .andExpect(status().isBadRequest());

        verify(service, never()).create(any());
    }

    @Test
    void createRejectsUnknownSeverity() throws Exception {
        mockMvc.perform(post("/api/v1/incidents").contentType(MediaType.APPLICATION_JSON)
                        .content(VALID_BODY.replace("CRITICAL", "APOCALYPTIC")))
                .andExpect(status().isBadRequest());

        verify(service, never()).create(any());
    }

    @Test
    void getReturns404ProblemWhenMissing() throws Exception {
        UUID id = UUID.randomUUID();
        when(service.get(id)).thenThrow(new IncidentNotFoundException(id));

        mockMvc.perform(get("/api/v1/incidents/{id}", id))
                .andExpect(status().isNotFound())
                .andExpect(header().string("Content-Type", MediaType.APPLICATION_PROBLEM_JSON_VALUE))
                .andExpect(jsonPath("$.title").value("Incident not found"));
    }

    @Test
    void getRejectsMalformedId() throws Exception {
        mockMvc.perform(get("/api/v1/incidents/not-a-uuid"))
                .andExpect(status().isBadRequest());
    }
}
