package com.incidentplatform.core.remediation;

/**
 * Lifecycle of a remediation proposal. Only PROPOSED can change, and only once: to APPROVED or REJECTED by a
 * person, or to EXPIRED after {@code expires_at}. A PROPOSED row past its {@code expires_at} is reported as
 * EXPIRED even before it is marked so.
 */
public enum ProposalStatus {
    PROPOSED,
    APPROVED,
    REJECTED,
    EXPIRED
}
