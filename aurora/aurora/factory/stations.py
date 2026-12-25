"""The manufacturing stations. Stations are code (reviewed, versioned with the platform), never tenant data.

Each station declares the artifacts it produces, whether a human decision is its exit gate, whether it must be performed by a
party independent of the producer, and which logical AI role may assist it (None = no AI role). An AI role is assistance only:
every station must remain operable from human-authored input (no AI provider is required for correctness).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

PHASES: tuple[str, ...] = ("discover", "design", "prototype", "build", "assure", "deliver", "operate")


@dataclass(frozen=True)
class Station:
    id: str                       # "S01".."S18" (stable; referenced by jobs and events)
    key: str                      # machine key
    phase: str                    # one of PHASES
    outputs: tuple[str, ...]      # artifact kinds produced
    human_gate: bool = False      # exit requires a recorded human decision (digest-bound approval)
    independent: bool = False     # must be performed by a party independent of the producer of the subject
    ai_role: str | None = None    # logical AI role that may assist (never mandatory)


STATIONS: tuple[Station, ...] = (
    Station("S01", "intake", "discover",
            ("product_brief", "stakeholder_map", "initial_scope", "initial_risks", "open_questions"), ai_role="product_analyst"),
    Station("S02", "requirements", "discover",
            ("requirements_specification", "traceability_matrix", "acceptance_criteria", "requirements_risk_report"),
            ai_role="requirements_engineer"),
    Station("S03", "feasibility", "discover", ("feasibility_report", "estimates"), ai_role="system_architect"),
    Station("S04", "architecture", "design",
            ("c4_model", "adr", "api_contract", "event_contract", "database_design", "deployment_architecture"),
            ai_role="system_architect"),
    Station("S05", "ux_design", "design", ("user_journeys", "screen_specifications", "design_tokens"),
            ai_role="ux_ui_assistant"),
    Station("S06", "prototype", "prototype", ("wireframe", "interactive_prototype", "technical_poc"),
            ai_role="prototype_engineer"),
    Station("S07", "prototype_validation", "prototype", ("prototype_validation_report", "prototype_approval"),
            human_gate=True),
    Station("S08", "planning", "build", ("roadmap", "work_breakdown", "schedule", "plan_approval"), human_gate=True),
    Station("S09", "development", "build", ("code_change",), ai_role="software_developer"),
    Station("S10", "integration", "build", ("integration_report",), ai_role="software_developer"),
    Station("S11", "build", "build", ("build_record", "build_artifact")),
    Station("S12", "testing", "assure", ("test_report",), ai_role="test_engineer"),
    Station("S13", "security", "assure", ("sbom", "vulnerability_report", "secret_scan_report", "license_report"),
            ai_role="security_analyst"),
    Station("S14", "verification", "assure", ("verification_record",), independent=True),
    Station("S15", "release", "deliver", ("release_candidate", "release_notes"), human_gate=True),
    Station("S16", "deployment", "deliver", ("deployment_request",), human_gate=True),
    Station("S17", "operations", "operate", ("runtime_observation",)),
    Station("S18", "maintenance", "operate", ("maintenance_item",)),
)
STATIONS_BY_ID: Mapping[str, Station] = {s.id: s for s in STATIONS}
assert len(STATIONS_BY_ID) == len(STATIONS) == 18
assert all(s.phase in PHASES for s in STATIONS)


def station(station_id: str) -> Station:
    try:
        return STATIONS_BY_ID[station_id]
    except KeyError:
        raise KeyError(f"unknown station {station_id!r}") from None


def station_json(s: Station) -> dict:
    return {"id": s.id, "key": s.key, "phase": s.phase, "outputs": list(s.outputs), "human_gate": s.human_gate,
            "independent": s.independent, "ai_role": s.ai_role}
