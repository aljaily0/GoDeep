"""Shared deterministic rig for the SOC tests (fake tools, fixed clock)."""
from datetime import datetime, timedelta, timezone

from aurora.agent_contract import (
    AgentExecutionContext, AgentManifest, AgentRequest, AutonomyLevel, EventType, ExecutionLimits,
)
from aurora.execution_guard import ExecutionGuard, ListEventSink
from aurora.platform_registry import ManifestRegistry
from aurora.soc_assets import Asset, AssetAuthority
from aurora.soc_policy import ContainmentApprovals, SocToolPolicy
from aurora.tool_gateway import ToolDefinition, ToolGateway

SEC = ("asset_id", "authorization_ref")


class Clock:
    def __init__(self):
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, s):
        self.now += timedelta(seconds=s)


class FakeTool:
    def __init__(self, name, action_class, state, fn, extra_sec=()):
        self.name, self.action_class, self.state, self.fn, self.extra = name, action_class, state, fn, extra_sec
        self.calls = []

    def definition(self):
        return ToolDefinition(name=self.name, action_class=self.action_class,
                              security_relevant_args=SEC + self.extra,
                              capabilities=("read_telemetry",) if self.action_class != "contain" else ("network_isolation",))

    def call(self, **kw):
        self.calls.append(kw)
        return self.fn(self.state, kw)


class Rig:
    def __init__(self, malicious=True, verify_ok=True):
        self.clock, self.sink = Clock(), ListEventSink()
        self.state = {"isolated": set()}
        self.authority = AssetAuthority(b"k" * 32, clock=self.clock)
        self.approvals = ContainmentApprovals(self.clock)
        self.gw = ToolGateway(self.sink, tool_policy=SocToolPolicy(self.authority, self.approvals))
        self.tools = {
            "observe_host": FakeTool("observe_host", "observe", self.state, lambda s, kw: {"events": 3}),
            "triage_alert": FakeTool("triage_alert", "triage", self.state,
                                     lambda s, kw: {"malicious": malicious}),
            "isolate_host": FakeTool("isolate_host", "contain", self.state,
                                     lambda s, kw: s["isolated"].add(kw["asset_id"]) or {"isolated": True},
                                     ("approval_ref",)),
            "check_isolation": FakeTool("check_isolation", "observe", self.state,
                                        lambda s, kw: {"contained": verify_ok and kw["asset_id"] in s["isolated"]}),
        }
        for t in self.tools.values():
            self.gw.register_tool(t, "user:ops")
        for tenant in ("t1", "t2"):
            self.gw.set_tenant_allowlist(tenant, set(self.tools), "user:ops")
        self.reg = ManifestRegistry()
        for lvl in AutonomyLevel:
            aid = f"soc_{lvl.value.lower()}"
            self.reg.register(AgentManifest(id=aid, name=aid, version="1.0.0", domain="soc",
                                            tool_permissions=sorted(self.tools), autonomy_level=lvl,
                                            max_autonomy_level=AutonomyLevel.L4,
                                            resource_limits=ExecutionLimits(max_steps=50)), "user:alice")
            if lvl.rank > 2:
                self.reg.grant_autonomy(aid, "1.0.0", lvl, "user:gina")
            self.reg.validate(aid, "1.0.0", "user:v")
            self.reg.approve(aid, "1.0.0", "user:bob")
            self.reg.activate(aid, "1.0.0", "user:bob")
        self.guard = ExecutionGuard(self.reg, self.sink)
        for tenant, aid in (("t1", "a1"), ("t2", "b1")):
            self.authority.register_asset(Asset(aid, tenant, "host", "user:owner", "prod", "high"), "user:ops")
        self.auth = self.issue("t1", ["a1"], ["observe", "triage", "contain"])
        self.n = 0

    def issue(self, tenant, assets, classes, secs=3600):
        return self.authority.issue(tenant, assets, classes, self.clock.now - timedelta(seconds=1),
                                    self.clock.now + timedelta(seconds=secs), "user:ciso", "incident response")

    def session(self, level="L2", tenant="t1", tools=None):
        self.n += 1
        ctx = AgentExecutionContext(tenant_id=tenant, project_id="p", task_id=f"task{self.n}", trace_id=f"tr{self.n}",
                                    sandbox_id="s", policy_version="pv", agent_version="1.0.0", model_version="n/a",
                                    allowed_tools=list(tools or self.tools), limits=ExecutionLimits(max_steps=20))
        return self.guard.authorize(AgentRequest(agent_id=f"soc_{level.lower()}", requested_by="user:alice",
                                                 input={}, context=ctx))

    def events(self, type_):
        return [e for e in self.sink.events if e.type == type_]

    def last_denial(self):
        return self.events(EventType.TOOL_DENIED)[-1].detail["denial"]
