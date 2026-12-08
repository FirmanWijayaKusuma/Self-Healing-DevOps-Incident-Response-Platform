package com.incidentplatform.core.investigation;

import com.incidentplatform.core.incident.IncidentNotFoundException;
import com.incidentplatform.core.incident.IncidentRepository;
import java.util.UUID;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

@Service
public class InvestigationService {

    private final InvestigationRepository investigations;
    private final IncidentRepository incidents;

    public InvestigationService(InvestigationRepository investigations, IncidentRepository incidents) {
        this.investigations = investigations;
        this.incidents = incidents;
    }

    /**
     * Returns the investigation of an incident. Throws {@link IncidentNotFoundException} for an unknown
     * incident and {@link InvestigationNotFoundException} while the worker has not finished yet.
     */
    @Transactional(readOnly = true)
    public Investigation getForIncident(UUID incidentId) {
        return investigations.findByIncidentId(incidentId).orElseThrow(() -> {
            if (!incidents.existsById(incidentId)) {
                return new IncidentNotFoundException(incidentId);
            }
            return new InvestigationNotFoundException(incidentId);
        });
    }
}
