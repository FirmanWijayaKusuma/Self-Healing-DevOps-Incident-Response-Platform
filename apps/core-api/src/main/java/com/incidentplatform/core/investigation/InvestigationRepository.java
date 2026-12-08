package com.incidentplatform.core.investigation;

import java.util.Optional;
import java.util.UUID;
import org.springframework.data.repository.Repository;

/** Read-only on purpose: extends {@link Repository}, not JpaRepository, so there is no save/delete. */
public interface InvestigationRepository extends Repository<Investigation, UUID> {

    Optional<Investigation> findByIncidentId(UUID incidentId);
}
