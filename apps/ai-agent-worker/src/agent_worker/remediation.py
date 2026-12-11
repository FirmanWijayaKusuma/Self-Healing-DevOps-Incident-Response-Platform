"""Remediation action catalog (allowlist) and validation of the actions the AI proposes.

Task 005a only *proposes* actions: a human approves or rejects them through core-api, and nothing is
executed. The catalog below is mirrored by core-api's `RemediationAction` enum
(apps/core-api/src/main/java/com/incidentplatform/core/remediation/RemediationAction.java) and by the CHECK
constraints of Flyway V5; tests/test_remediation.py fails as soon as the three differ.

Parameters: every action requires `targetService`, which must equal the incident's serviceName (the model
may only propose actions on the service that raised the incident). Some actions take more parameters (see
`ActionSpec.parameters`); every listed parameter is required and no other key is allowed.

Problem messages never contain values from the model's answer (they are logged): they name the item, the
field and the rule, never the content.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict

TARGET_SERVICE = "targetService"
MAX_PROPOSED_ACTIONS = 3
MAX_RATIONALE_CHARS = 1_000
_ITEM_KEYS = frozenset({"actionType", "parameters", "rationale"})


class RiskLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


@dataclass(frozen=True)
class IntParameter:
    """An integer parameter with an inclusive range. JSON booleans and decimals (3.0) are not integers."""

    name: str
    minimum: int
    maximum: int

    def problem(self, value: Any) -> str | None:
        if type(value) is not int:
            return f"parameters.{self.name} must be an integer"
        if not self.minimum <= value <= self.maximum:
            return f"parameters.{self.name} must be between {self.minimum} and {self.maximum}"
        return None


@dataclass(frozen=True)
class ActionSpec:
    risk: RiskLevel
    parameters: tuple[IntParameter, ...] = ()

    @property
    def parameter_names(self) -> frozenset[str]:
        return frozenset({TARGET_SERVICE, *(parameter.name for parameter in self.parameters)})


CATALOG: Mapping[str, ActionSpec] = MappingProxyType({
    "RESTART_SERVICE": ActionSpec(RiskLevel.MEDIUM),
    "SCALE_UP": ActionSpec(RiskLevel.MEDIUM, (IntParameter("replicas", 1, 10),)),
    "ROLLBACK_DEPLOYMENT": ActionSpec(RiskLevel.HIGH),
    "CLEAR_CACHE": ActionSpec(RiskLevel.LOW),
    "NOTIFY_ONCALL": ActionSpec(RiskLevel.LOW),
})


class InvalidProposalError(ValueError):
    """A proposed action breaks the catalog. The message names the rule, never the model's values."""


class ProposedAction(BaseModel):
    """A validated proposal: catalog action, canonical parameters, risk from the catalog (never the model)."""

    model_config = ConfigDict(frozen=True)

    action_type: str
    risk_level: RiskLevel
    parameters: dict[str, Any]
    rationale: str


def validate_parameters(action_type: Any, parameters: Any, service_name: str) -> dict[str, Any]:
    """Returns the parameters in canonical form, or raises InvalidProposalError."""
    spec = CATALOG.get(action_type) if isinstance(action_type, str) else None
    if spec is None:
        raise InvalidProposalError("actionType is not in the remediation catalog")
    if not isinstance(parameters, dict):
        raise InvalidProposalError("parameters must be an object")
    unknown = parameters.keys() - spec.parameter_names
    if unknown:
        raise InvalidProposalError(f"parameters has {len(unknown)} key(s) not allowed for {action_type}")
    missing = sorted(spec.parameter_names - parameters.keys())
    if missing:
        raise InvalidProposalError(f"parameters is missing {', '.join(missing)}")
    if parameters[TARGET_SERVICE] != service_name:  # also rejects non-strings
        raise InvalidProposalError(f"parameters.{TARGET_SERVICE} must equal the incident's serviceName")
    for parameter in spec.parameters:
        problem = parameter.problem(parameters[parameter.name])
        if problem:
            raise InvalidProposalError(problem)
    return {TARGET_SERVICE: service_name, **{p.name: parameters[p.name] for p in spec.parameters}}


def parse_proposals(raw: Any, service_name: str) -> tuple[tuple[ProposedAction, ...], tuple[str, ...]]:
    """Validates the optional `proposedActions` of the model's answer.

    Returns (accepted proposals, problems). A bad item is dropped and reported; it never invalidates the
    investigation. Problems are safe to log: "item <n>: <rule>". At most MAX_PROPOSED_ACTIONS items are
    considered, and an actionType is accepted once.
    """
    if raw is None:
        return (), ()
    if not isinstance(raw, list):
        return (), ("proposedActions must be an array",)
    accepted: list[ProposedAction] = []
    problems: list[str] = []
    for index, item in enumerate(raw, start=1):
        if index > MAX_PROPOSED_ACTIONS:
            problems.append(f"item {index}: more than {MAX_PROPOSED_ACTIONS} proposed actions")
            continue
        try:
            accepted.append(_proposal(item, service_name, {p.action_type for p in accepted}))
        except InvalidProposalError as exc:
            problems.append(f"item {index}: {exc}")
    return tuple(accepted), tuple(problems)


def _proposal(item: Any, service_name: str, seen: set[str]) -> ProposedAction:
    if not isinstance(item, dict):
        raise InvalidProposalError("must be an object")
    if item.keys() != _ITEM_KEYS:
        missing = sorted(_ITEM_KEYS - item.keys())
        unknown = len(item.keys() - _ITEM_KEYS)
        raise InvalidProposalError(
            "must have exactly the keys actionType, parameters, rationale"
            + (f" (missing {', '.join(missing)})" if missing else "")
            + (f" ({unknown} unknown key(s))" if unknown else ""))
    parameters = validate_parameters(item["actionType"], item["parameters"], service_name)
    action_type = item["actionType"]
    if action_type in seen:
        raise InvalidProposalError(f"duplicate actionType {action_type}")
    rationale = item["rationale"]
    if not isinstance(rationale, str) or not rationale.strip():
        raise InvalidProposalError("rationale must be a non-empty string")
    rationale = rationale.strip()
    if len(rationale) > MAX_RATIONALE_CHARS:
        raise InvalidProposalError(f"rationale is longer than {MAX_RATIONALE_CHARS} characters")
    return ProposedAction(action_type=action_type, risk_level=CATALOG[action_type].risk, parameters=parameters,
                          rationale=rationale)


def prompt_catalog() -> str:
    """The catalog as described to the model (part of the static system prompt)."""
    lines = []
    for action_type, spec in CATALOG.items():
        extra = "".join(f', "{p.name}": integer {p.minimum}-{p.maximum}' for p in spec.parameters)
        lines.append(f'  {action_type} (risk {spec.risk}): parameters {{"{TARGET_SERVICE}": serviceName{extra}}}')
    return "\n".join(lines)
