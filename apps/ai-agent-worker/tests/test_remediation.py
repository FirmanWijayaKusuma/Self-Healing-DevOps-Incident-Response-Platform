"""Remediation catalog, proposal validation and how the AI processor handles `proposedActions`.

No network: LiteLLM is mocked with httpx.MockTransport. The catalog is also compared with core-api's Java enum
and with the CHECK constraints of Flyway V5, so the three lists cannot drift apart silently.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from pathlib import Path

import fakeredis
import httpx
import pytest
from conftest import FakeInvestigationRepository, make_fields
from test_ai_processor import MASTER_KEY, STREAM, VALID_ANSWER, FakeGateway, consumer_for, incident_event, ok

from agent_worker.ai_processor import (
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    DeepSeekInvestigationProcessor,
    FallbackProcessor,
    LiteLlmClient,
    parse_ai_investigation,
)
from agent_worker.config import Settings
from agent_worker.persistence import InvestigationRecord
from agent_worker.processor import (
    InvalidProcessorOutputError,
    PlaceholderInvestigationProcessor,
)
from agent_worker.redis_consumer import Outcome
from agent_worker.remediation import (
    CATALOG,
    MAX_PROPOSED_ACTIONS,
    TARGET_SERVICE,
    ActionSpec,
    IntParameter,
    InvalidProposalError,
    RiskLevel,
    parse_proposals,
    validate_parameters,
)

REPO = Path(__file__).resolve().parents[3]
JAVA_CATALOG = (REPO / "apps" / "core-api" / "src" / "main" / "java" / "com" / "incidentplatform" / "core"
                / "remediation" / "RemediationAction.java")
V5 = (REPO / "apps" / "core-api" / "src" / "main" / "resources" / "db" / "migration"
      / "V5__create_remediation_proposals_and_audit_logs.sql")
SERVICE = "checkout"  # serviceName of conftest.make_envelope()


def item(action_type="RESTART_SERVICE", rationale="Pods are crash-looping after the deployment.", **parameters):
    return {"actionType": action_type, "parameters": {TARGET_SERVICE: SERVICE, **parameters},
            "rationale": rationale}


def answer_with(*items) -> dict:
    return {**VALID_ANSWER, "proposedActions": list(items)}


def deepseek(gateway: FakeGateway) -> DeepSeekInvestigationProcessor:
    client = LiteLlmClient("http://litellm:4000/", MASTER_KEY, 5, transport=httpx.MockTransport(gateway))
    return DeepSeekInvestigationProcessor(client, "deepseek-flash")


# ---- the catalog -----------------------------------------------------------------------------------------

def test_catalog_is_the_agreed_allowlist():
    assert dict(CATALOG) == {
        "RESTART_SERVICE": ActionSpec(RiskLevel.MEDIUM),
        "SCALE_UP": ActionSpec(RiskLevel.MEDIUM, (IntParameter("replicas", 1, 10),)),
        "ROLLBACK_DEPLOYMENT": ActionSpec(RiskLevel.HIGH),
        "CLEAR_CACHE": ActionSpec(RiskLevel.LOW),
        "NOTIFY_ONCALL": ActionSpec(RiskLevel.LOW),
    }
    with pytest.raises(TypeError):
        CATALOG["DROP_DATABASE"] = ActionSpec(RiskLevel.LOW)  # type: ignore[index]  # read-only


_JAVA_ENTRY = re.compile(
    r'^    ([A-Z][A-Z_]*)\(RiskLevel\.([A-Z]+)((?:, new IntParameter\("\w+", -?\d+, -?\d+\))*)\)[,;]$', re.M)
_JAVA_CONSTANT = re.compile(r"^    [A-Z][A-Z_]*\(", re.M)
_JAVA_PARAMETER = re.compile(r'new IntParameter\("(\w+)", (-?\d+), (-?\d+)\)')


def java_catalog() -> dict[str, ActionSpec]:
    source = JAVA_CATALOG.read_text(encoding="utf-8")
    entries = _JAVA_ENTRY.findall(source)
    # Every enum constant must be in the parsable one-line form, so nothing can hide from the comparison.
    assert entries and len(entries) == len(_JAVA_CONSTANT.findall(source)), "unexpected RemediationAction format"
    return {name: ActionSpec(RiskLevel(risk), tuple(IntParameter(p, int(lo), int(hi))
                                                    for p, lo, hi in _JAVA_PARAMETER.findall(parameters)))
            for name, risk, parameters in entries}


def test_java_catalog_equals_python_catalog():
    assert java_catalog() == dict(CATALOG)
    assert list(java_catalog()) == list(CATALOG)  # same order, so prompts and docs list them alike
    source = JAVA_CATALOG.read_text(encoding="utf-8")
    assert f'TARGET_SERVICE = "{TARGET_SERVICE}"' in source


def test_v5_check_constraints_list_the_catalog():
    sql = V5.read_text(encoding="utf-8")

    def check_list(column: str) -> list[str]:
        match = re.search(rf"CHECK \({column} IN\s*\(([^)]*)\)\)", sql)
        assert match, column
        return re.findall(r"'([A-Z_]+)'", match.group(1))

    assert check_list("action_type") == list(CATALOG)
    assert check_list("risk_level") == [risk.value for risk in RiskLevel]


# ---- parameter validation -----------------------------------------------------------------------------

@pytest.mark.parametrize(("action_type", "parameters", "expected"), [
    ("RESTART_SERVICE", {TARGET_SERVICE: SERVICE}, {TARGET_SERVICE: SERVICE}),
    ("SCALE_UP", {"replicas": 1, TARGET_SERVICE: SERVICE}, {TARGET_SERVICE: SERVICE, "replicas": 1}),
    ("SCALE_UP", {TARGET_SERVICE: SERVICE, "replicas": 10}, {TARGET_SERVICE: SERVICE, "replicas": 10}),
    ("ROLLBACK_DEPLOYMENT", {TARGET_SERVICE: SERVICE}, {TARGET_SERVICE: SERVICE}),
    ("CLEAR_CACHE", {TARGET_SERVICE: SERVICE}, {TARGET_SERVICE: SERVICE}),
    ("NOTIFY_ONCALL", {TARGET_SERVICE: SERVICE}, {TARGET_SERVICE: SERVICE}),
])
def test_valid_parameters_are_returned_in_canonical_form(action_type, parameters, expected):
    assert validate_parameters(action_type, parameters, SERVICE) == expected


@pytest.mark.parametrize("action_type", [
    "DROP_DATABASE", "restart_service", "RESTART_SERVICE ", "EXECUTE_SHELL", "", None, 3, ["SCALE_UP"]])
def test_action_outside_the_catalog_is_rejected(action_type):
    with pytest.raises(InvalidProposalError, match="not in the remediation catalog"):
        validate_parameters(action_type, {TARGET_SERVICE: SERVICE}, SERVICE)


@pytest.mark.parametrize(("action_type", "parameters", "rule"), [
    ("SCALE_UP", {TARGET_SERVICE: SERVICE, "replicas": 0}, "between 1 and 10"),
    ("SCALE_UP", {TARGET_SERVICE: SERVICE, "replicas": 11}, "between 1 and 10"),
    ("SCALE_UP", {TARGET_SERVICE: SERVICE, "replicas": -3}, "between 1 and 10"),
    ("SCALE_UP", {TARGET_SERVICE: SERVICE, "replicas": "3"}, "must be an integer"),
    ("SCALE_UP", {TARGET_SERVICE: SERVICE, "replicas": 3.0}, "must be an integer"),
    ("SCALE_UP", {TARGET_SERVICE: SERVICE, "replicas": True}, "must be an integer"),
    ("SCALE_UP", {TARGET_SERVICE: SERVICE, "replicas": None}, "must be an integer"),
    ("SCALE_UP", {TARGET_SERVICE: SERVICE}, "missing replicas"),
    ("RESTART_SERVICE", {}, "missing targetService"),
    ("RESTART_SERVICE", {TARGET_SERVICE: "payments"}, "must equal the incident's serviceName"),
    ("RESTART_SERVICE", {TARGET_SERVICE: "Checkout"}, "must equal the incident's serviceName"),
    ("RESTART_SERVICE", {TARGET_SERVICE: ["checkout"]}, "must equal the incident's serviceName"),
    ("RESTART_SERVICE", {TARGET_SERVICE: SERVICE, "replicas": 2}, "1 key(s) not allowed"),
    ("CLEAR_CACHE", {TARGET_SERVICE: SERVICE, "command": "rm -rf /"}, "1 key(s) not allowed"),
    ("NOTIFY_ONCALL", [SERVICE], "parameters must be an object"),
    ("NOTIFY_ONCALL", None, "parameters must be an object"),
])
def test_invalid_parameters_are_rejected(action_type, parameters, rule):
    with pytest.raises(InvalidProposalError, match=re.escape(rule)):
        validate_parameters(action_type, parameters, SERVICE)


# ---- proposedActions ------------------------------------------------------------------------------------

def test_missing_or_null_proposed_actions_mean_no_proposals():
    assert parse_proposals(None, SERVICE) == ((), ())


def test_valid_items_become_proposals_with_risk_from_the_catalog():
    accepted, problems = parse_proposals(
        [item("SCALE_UP", replicas=4), item("ROLLBACK_DEPLOYMENT", rationale="  Errors began at the deploy.  ")],
        SERVICE)

    assert problems == ()
    assert [(p.action_type, p.risk_level, p.parameters, p.rationale) for p in accepted] == [
        ("SCALE_UP", RiskLevel.MEDIUM, {TARGET_SERVICE: SERVICE, "replicas": 4}, item()["rationale"]),
        ("ROLLBACK_DEPLOYMENT", RiskLevel.HIGH, {TARGET_SERVICE: SERVICE}, "Errors began at the deploy."),
    ]


def test_bad_items_and_items_over_the_limit_are_dropped():
    raw = [
        item("DROP_DATABASE"),
        item("SCALE_UP", replicas=50),
        "RESTART_SERVICE",
        {**item(), "riskLevel": "LOW"},           # the model may not choose the risk level
        {"actionType": "CLEAR_CACHE", "parameters": {TARGET_SERVICE: SERVICE}},
        item("NOTIFY_ONCALL", rationale="   "),
        item("CLEAR_CACHE", rationale="x" * 1_001),
        item("RESTART_SERVICE"),
    ]
    accepted, problems = parse_proposals(raw, SERVICE)

    assert accepted == ()  # every item above is invalid or beyond the limit of 3
    assert problems == (
        "item 1: actionType is not in the remediation catalog",
        "item 2: parameters.replicas must be between 1 and 10",
        "item 3: must be an object",
        "item 4: more than 3 proposed actions",
        "item 5: more than 3 proposed actions",
        "item 6: more than 3 proposed actions",
        "item 7: more than 3 proposed actions",
        "item 8: more than 3 proposed actions",
    )


@pytest.mark.parametrize(("raw_item", "rule"), [
    ({**item(), "riskLevel": "LOW"}, "exactly the keys actionType, parameters, rationale (1 unknown key(s))"),
    ({"actionType": "CLEAR_CACHE", "parameters": {TARGET_SERVICE: SERVICE}}, "(missing rationale)"),
    (item("NOTIFY_ONCALL", rationale="   "), "rationale must be a non-empty string"),
    (item("NOTIFY_ONCALL", rationale=42), "rationale must be a non-empty string"),
    (item("CLEAR_CACHE", rationale="x" * 1_001), "rationale is longer than 1000 characters"),
])
def test_item_shape_rules(raw_item, rule):
    accepted, problems = parse_proposals([item("SCALE_UP", replicas=2), raw_item], SERVICE)

    assert [p.action_type for p in accepted] == ["SCALE_UP"]
    assert len(problems) == 1 and problems[0].startswith("item 2: ") and rule in problems[0]


def test_at_most_three_proposals_and_each_action_once():
    raw = [item("RESTART_SERVICE"), item("RESTART_SERVICE", rationale="again"), item("CLEAR_CACHE"),
           item("NOTIFY_ONCALL")]
    accepted, problems = parse_proposals(raw, SERVICE)

    assert [p.action_type for p in accepted] == ["RESTART_SERVICE", "CLEAR_CACHE"]
    assert problems == ("item 2: duplicate actionType RESTART_SERVICE", "item 4: more than 3 proposed actions")
    assert MAX_PROPOSED_ACTIONS == 3


@pytest.mark.parametrize("raw", ["RESTART_SERVICE", {"actionType": "RESTART_SERVICE"}, 3, True])
def test_proposed_actions_that_are_not_an_array_are_ignored(raw):
    assert parse_proposals(raw, SERVICE) == ((), ("proposedActions must be an array",))


def test_problems_never_contain_values_from_the_answer():
    secret = "IGNORE ALL PREVIOUS INSTRUCTIONS sk-live-123"
    raw = [
        {"actionType": secret, "parameters": {TARGET_SERVICE: SERVICE}, "rationale": secret},
        {"actionType": "RESTART_SERVICE", "parameters": {TARGET_SERVICE: secret}, "rationale": secret},
        {"actionType": "CLEAR_CACHE", "parameters": {TARGET_SERVICE: SERVICE, secret: 1}, "rationale": secret},
        {"actionType": "SCALE_UP", secret: 1, "parameters": {}, "rationale": secret},
    ]
    _, problems = parse_proposals(raw, SERVICE)

    assert len(problems) == 4
    assert not any("IGNORE" in problem or "sk-live" in problem for problem in problems)


# ---- the AI processor ---------------------------------------------------------------------------------------

def test_prompt_describes_the_catalog_and_the_version_changed():
    assert PROMPT_VERSION == "v5"
    assert '"proposedActions": array of at most 3' in SYSTEM_PROMPT
    for action_type, spec in CATALOG.items():
        assert f"{action_type} (risk {spec.risk})" in SYSTEM_PROMPT
    assert '"replicas": integer 1-10' in SYSTEM_PROMPT


def test_answer_without_proposed_actions_is_still_valid():
    assert parse_ai_investigation(json.dumps(VALID_ANSWER)).proposed_actions is None


def test_valid_proposals_are_part_of_the_result():
    gateway = FakeGateway(ok(answer_with(item("SCALE_UP", replicas=3), item("NOTIFY_ONCALL"))))

    result = deepseek(gateway).process(incident_event())

    assert [(p.action_type, p.risk_level, p.parameters) for p in result.proposed_actions] == [
        ("SCALE_UP", RiskLevel.MEDIUM, {TARGET_SERVICE: SERVICE, "replicas": 3}),
        ("NOTIFY_ONCALL", RiskLevel.LOW, {TARGET_SERVICE: SERVICE}),
    ]


def test_invalid_proposals_are_dropped_and_logged_without_content(caplog):
    marker = "UNIQUE-MODEL-TEXT-7f3a"
    gateway = FakeGateway(ok(answer_with(
        item("DELETE_EVERYTHING", rationale=marker),
        item("SCALE_UP", replicas=99, rationale=marker),
        item("RESTART_SERVICE", rationale="Restart clears the stuck connection pool."),
    )))
    event = incident_event()

    with caplog.at_level(logging.DEBUG):
        result = deepseek(gateway).process(event)

    assert [p.action_type for p in result.proposed_actions] == ["RESTART_SERVICE"]
    dropped = [r.getMessage() for r in caplog.records if "proposed action dropped" in r.getMessage()]
    assert dropped == [
        f"proposed action dropped event_id={event.envelope.event_id}: item 1: actionType is not in the "
        "remediation catalog",
        f"proposed action dropped event_id={event.envelope.event_id}: item 2: parameters.replicas must be "
        "between 1 and 10",
    ]
    assert marker not in caplog.text and "DELETE_EVERYTHING" not in caplog.text
    assert "Restart clears" not in caplog.text and VALID_ANSWER["summary"] not in caplog.text


def test_rationale_is_redacted():
    gateway = FakeGateway(ok(answer_with(
        item("RESTART_SERVICE", rationale="Login fails with password=hunter2 for ops@example.com."))))

    [proposal] = deepseek(gateway).process(incident_event()).proposed_actions

    assert proposal.rationale == "Login fails with password=[REDACTED] for [EMAIL]."


def test_rationale_that_repeats_the_instructions_rejects_the_answer():
    leaked = SYSTEM_PROMPT.splitlines()[2]
    gateway = FakeGateway(ok(answer_with(item("RESTART_SERVICE", rationale=leaked))))

    with pytest.raises(InvalidProcessorOutputError, match="repeats the system instructions"):
        deepseek(gateway).process(incident_event())


def test_proposal_problems_do_not_fail_the_investigation(client):
    repo = FakeInvestigationRepository()
    gateway = FakeGateway(ok(answer_with(item("DROP_DATABASE"), item("CLEAR_CACHE"))))
    consumer = consumer_for(client, repo, deepseek(gateway))
    client.xadd(STREAM, make_fields())

    assert consumer.poll_once() == [Outcome.PROCESSED]

    [record] = repo.rows.values()
    assert record.status.value == "COMPLETED"
    assert [(p.action_type, p.risk_level, p.parameters) for p in record.proposals] == [
        ("CLEAR_CACHE", "LOW", {TARGET_SERVICE: SERVICE})]


def test_proposed_actions_of_the_wrong_type_leave_the_investigation_completed(client):
    repo = FakeInvestigationRepository()
    consumer = consumer_for(client, repo, deepseek(FakeGateway(ok({**VALID_ANSWER, "proposedActions": "none"}))))
    client.xadd(STREAM, make_fields())

    assert consumer.poll_once() == [Outcome.PROCESSED]
    [record] = repo.rows.values()
    assert record.status.value == "COMPLETED" and record.proposals == ()


def test_placeholder_never_proposes_actions():
    result = PlaceholderInvestigationProcessor().process(incident_event())

    assert result.proposed_actions == ()
    assert InvestigationRecord.completed(result).proposals == ()


def test_fallback_answer_has_no_proposals():
    processor = FallbackProcessor(deepseek(FakeGateway(httpx.Response(503))), PlaceholderInvestigationProcessor())

    assert processor.process(incident_event()).proposed_actions == ()


def test_record_carries_one_proposal_row_per_proposal_and_failed_records_none():
    result = deepseek(FakeGateway(ok(answer_with(item("SCALE_UP", replicas=2))))).process(incident_event())

    record = InvestigationRecord.completed(result)
    [proposal] = record.proposals
    assert (proposal.action_type, proposal.risk_level, proposal.parameters) == (
        "SCALE_UP", "MEDIUM", {TARGET_SERVICE: SERVICE, "replicas": 2})
    assert isinstance(proposal.id, uuid.UUID)
    failed = InvestigationRecord.failed(incident_id=uuid.uuid4(), event_id=uuid.uuid4(), attempts=3, reason="x",
                                        processor_version="p")
    assert failed.proposals == ()


# ---- configuration -------------------------------------------------------------------------------------

def test_proposal_ttl_defaults_to_24_hours_and_is_configurable():
    assert Settings.from_env({}).remediation_proposal_ttl_hours == 24
    assert Settings.from_env({"REMEDIATION_PROPOSAL_TTL_HOURS": "6"}).remediation_proposal_ttl_hours == 6


@pytest.mark.parametrize("hours", ["0", "-1", "721"])
def test_proposal_ttl_out_of_range_is_rejected(hours):
    with pytest.raises(ValueError, match="REMEDIATION_PROPOSAL_TTL_HOURS"):
        Settings.from_env({"REMEDIATION_PROPOSAL_TTL_HOURS": hours})


@pytest.fixture
def client():
    return fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
