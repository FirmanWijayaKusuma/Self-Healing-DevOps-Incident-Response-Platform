package com.incidentplatform.core.remediation;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.incident.IncidentNotFoundException;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.WebMvcTest;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

@WebMvcTest(RemediationController.class)
class RemediationControllerTest {

    private static final UUID ID = UUID.fromString("7d1f6c1e-3d8a-4a55-9a43-0d2f4cbbd001");
    private static final UUID INCIDENT = UUID.fromString("7d1f6c1e-3d8a-4a55-9a43-0d2f4cbbd002");

    @Autowired
    private MockMvc mockMvc;

    @MockitoBean
    private RemediationService service;

    private static RemediationProposal proposal(ProposalStatus status) {
        Instant created = Instant.parse("2026-12-11T10:00:00Z");
        return new RemediationProposal(ID, INCIDENT, UUID.randomUUID(), "SCALE_UP",
                Map.of("targetService", "checkout", "replicas", 3), "MEDIUM", "Queue is backing up.", status,
                status == ProposalStatus.APPROVED ? "alice" : null, null,
                status == ProposalStatus.APPROVED ? created.plusSeconds(60) : null, created.plusSeconds(86_400),
                created, created);
    }

    @Test
    void listsProposalsOfAnIncident() throws Exception {
        when(service.listForIncident(INCIDENT)).thenReturn(List.of(proposal(ProposalStatus.PROPOSED)));

        mockMvc.perform(get("/api/v1/incidents/{id}/remediations", INCIDENT))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$[0].id").value(ID.toString()))
                .andExpect(jsonPath("$[0].actionType").value("SCALE_UP"))
                .andExpect(jsonPath("$[0].parameters.replicas").value(3))
                .andExpect(jsonPath("$[0].riskLevel").value("MEDIUM"))
                .andExpect(jsonPath("$[0].status").value("PROPOSED"))
                .andExpect(jsonPath("$[0].expiresAt").value("2026-12-12T10:00:00Z"));
    }

    @Test
    void unknownIncidentIs404() throws Exception {
        when(service.listForIncident(INCIDENT)).thenThrow(new IncidentNotFoundException(INCIDENT));
        when(service.auditLog(INCIDENT)).thenThrow(new IncidentNotFoundException(INCIDENT));

        mockMvc.perform(get("/api/v1/incidents/{id}/remediations", INCIDENT))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.title").value("Incident not found"));
        mockMvc.perform(get("/api/v1/incidents/{id}/audit-log", INCIDENT))
                .andExpect(status().isNotFound());
    }

    @Test
    void approveReturnsTheDecidedProposal() throws Exception {
        when(service.approve(eq(ID), any())).thenReturn(proposal(ProposalStatus.APPROVED));

        mockMvc.perform(post("/api/v1/remediations/{id}/approve", ID).contentType(MediaType.APPLICATION_JSON)
                        .content("{\"actor\":\"alice\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("APPROVED"))
                .andExpect(jsonPath("$.decidedBy").value("alice"));
        verify(service).approve(ID, new DecisionRequest("alice", null));
    }

    @ParameterizedTest
    @ValueSource(strings = {"{}", "{\"actor\":\"\"}", "{\"actor\":\"   \"}", "{\"actor\":null,\"reason\":\"x\"}"})
    void actorIsRequired(String body) throws Exception {
        for (String decision : List.of("approve", "reject")) {
            mockMvc.perform(post("/api/v1/remediations/{id}/" + decision, ID)
                            .contentType(MediaType.APPLICATION_JSON).content(body))
                    .andExpect(status().isBadRequest());
        }
        verify(service, never()).approve(any(), any());
        verify(service, never()).reject(any(), any());
    }

    @Test
    void tooLongActorOrReasonAndMissingBodyAre400() throws Exception {
        String longActor = "a".repeat(101);
        String longReason = "r".repeat(2001);
        mockMvc.perform(post("/api/v1/remediations/{id}/approve", ID).contentType(MediaType.APPLICATION_JSON)
                        .content("{\"actor\":\"" + longActor + "\"}"))
                .andExpect(status().isBadRequest());
        mockMvc.perform(post("/api/v1/remediations/{id}/reject", ID).contentType(MediaType.APPLICATION_JSON)
                        .content("{\"actor\":\"alice\",\"reason\":\"" + longReason + "\"}"))
                .andExpect(status().isBadRequest());
        mockMvc.perform(post("/api/v1/remediations/{id}/approve", ID).contentType(MediaType.APPLICATION_JSON))
                .andExpect(status().isBadRequest());
        verify(service, never()).approve(any(), any());
        verify(service, never()).reject(any(), any());
    }

    @Test
    void serviceErrorsMapToProblemDetails() throws Exception {
        when(service.approve(eq(ID), any())).thenThrow(new RemediationProposalNotFoundException(ID));
        mockMvc.perform(post("/api/v1/remediations/{id}/approve", ID).contentType(MediaType.APPLICATION_JSON)
                        .content("{\"actor\":\"alice\"}"))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.title").value("Remediation proposal not found"));

        when(service.reject(eq(ID), any())).thenThrow(new DecisionReasonRequiredException("A reason is required"));
        mockMvc.perform(post("/api/v1/remediations/{id}/reject", ID).contentType(MediaType.APPLICATION_JSON)
                        .content("{\"actor\":\"alice\"}"))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.title").value("Reason required"));

        when(service.approve(eq(ID), any())).thenThrow(ProposalConflictException.alreadyDecided(ID,
                ProposalStatus.REJECTED));
        mockMvc.perform(post("/api/v1/remediations/{id}/approve", ID).contentType(MediaType.APPLICATION_JSON)
                        .content("{\"actor\":\"alice\"}"))
                .andExpect(status().isConflict())
                .andExpect(jsonPath("$.title").value("Remediation proposal already decided"));
    }

    @Test
    void returnsTheExecutionOfAProposal() throws Exception {
        Instant started = Instant.parse("2026-12-11T10:05:00Z");
        UUID executionId = UUID.randomUUID();
        when(service.execution(ID)).thenReturn(new RemediationExecution(executionId, ID, UUID.randomUUID(),
                "FAILED", "simulated-v1", null, "simulated failure for SCALE_UP", started, started.plusSeconds(1),
                started, started.plusSeconds(1)));

        mockMvc.perform(get("/api/v1/remediations/{id}/execution", ID))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.id").value(executionId.toString()))
                .andExpect(jsonPath("$.proposalId").value(ID.toString()))
                .andExpect(jsonPath("$.status").value("FAILED"))
                .andExpect(jsonPath("$.executor").value("simulated-v1"))
                .andExpect(jsonPath("$.result").isEmpty())
                .andExpect(jsonPath("$.error").value("simulated failure for SCALE_UP"))
                .andExpect(jsonPath("$.finishedAt").value("2026-12-11T10:05:01Z"));
    }

    @Test
    void missingExecutionOrProposalIs404() throws Exception {
        when(service.execution(ID)).thenThrow(new RemediationExecutionNotFoundException(ID));
        mockMvc.perform(get("/api/v1/remediations/{id}/execution", ID))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.title").value("Remediation execution not found"));

        when(service.execution(INCIDENT)).thenThrow(new RemediationProposalNotFoundException(INCIDENT));
        mockMvc.perform(get("/api/v1/remediations/{id}/execution", INCIDENT))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.title").value("Remediation proposal not found"));
    }

    @Test
    void malformedIdIs400() throws Exception {
        mockMvc.perform(post("/api/v1/remediations/not-a-uuid/approve").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"actor\":\"alice\"}"))
                .andExpect(status().isBadRequest());
    }
}
