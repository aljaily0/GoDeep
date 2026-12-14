import pytest
from aurora.agent import AgentContext
from aurora.agent_factory import build_default_registry
from aurora.contracts import TaskSpec

@pytest.mark.asyncio
async def test_all_17_specialized_agents_register():
    r=build_default_registry()
    assert len(r.list_agents()) == 17
    assert "meta_agent" in r.list_agents()

@pytest.mark.asyncio
async def test_requirements_agent_deduplicates_case_and_whitespace():
    a=build_default_registry().get("requirements")
    t=TaskSpec(name="req",assigned_agent="requirements",constraints={"payload":{"requirements":[
        {"statement":" User signs in "},{"statement":"user SIGNS IN"}]}})
    result=await a.execute(t,AgentContext(correlation_id="test"))
    assert result.metadata["report"]["count"] == 1
    assert len(result.metadata["report"]["duplicates"]) == 1

@pytest.mark.asyncio
async def test_architecture_agent_detects_dependency_cycle():
    a=build_default_registry().get("architecture")
    t=TaskSpec(name="arch",assigned_agent="architecture",constraints={"payload":{"components":[
        {"name":"api","depends_on":["worker"]},{"name":"worker","depends_on":["api"]}]}})
    result=await a.execute(t,AgentContext(correlation_id="test"))
    assert result.metadata["report"]["dependency_cycles"]

@pytest.mark.asyncio
async def test_security_agent_reports_unattested_controls():
    a=build_default_registry().get("security")
    t=TaskSpec(name="sec",assigned_agent="security",constraints={"payload":{"security_controls":{"authentication":True}}})
    report=(await a.execute(t,AgentContext(correlation_id="test"))).metadata["report"]
    assert not report["valid"]
    assert "least_privilege" in report["missing_or_unattested_controls"]

@pytest.mark.asyncio
async def test_meta_agent_cannot_change_governance_or_escalate():
    a=build_default_registry().get("meta_agent")
    t=TaskSpec(name="meta",assigned_agent="meta_agent",constraints={"payload":{"agent_metrics":[
        {"agent_id":"demo","success_rate":0.8}]}})
    report=(await a.execute(t,AgentContext(correlation_id="test"))).metadata["report"]
    assert report["governance_mutation_allowed"] is False
    assert report["privilege_escalation_allowed"] is False

@pytest.mark.asyncio
async def test_backend_agent_validates_api_change_plan():
    a=build_default_registry().get("backend")
    t=TaskSpec(name="backend",assigned_agent="backend",constraints={"payload":{"api_changes":[
        {"method":"GET","path":"/items"}]}})
    report=(await a.execute(t,AgentContext(correlation_id="test"))).metadata["report"]
    assert report["valid"] is True
    assert report["mode"] == "plan_validation_only"
