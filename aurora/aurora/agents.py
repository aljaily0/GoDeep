from __future__ import annotations
from typing import Any
from aurora.agent import Agent, AgentContext
from aurora.contracts import AgentResult, TaskSpec

class StructuredAgent(Agent):
    # Source of truth for catalog agents is agent_catalog.json / the registered manifest
    # (0.2.0); runtime version must equal it or governed lookup fails closed.
    version = "0.2.0"
    role = "engineering_analysis"
    required = ""
    async def execute(self, task: TaskSpec, context: AgentContext):
        payload = task.constraints.get("payload", {})
        if not isinstance(payload, dict):
            raise ValueError("constraints.payload must be an object")
        report = self.analyze(payload)
        report.update({"agent": self.agent_id, "version": self.version,
                       "role": self.role, "task_id": str(task.task_id),
                       "correlation_id": context.correlation_id})
        if self.required and self.required not in payload:
            report["missing_input"] = self.required
            report["complete"] = False
        else:
            report["complete"] = bool(report.get("valid", True))
        return AgentResult(summary=f"{self.role} analysis completed",
                           metadata={"report": report})
    def analyze(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

class RequirementsAgent(StructuredAgent):
    agent_id="requirements"; role="requirements_analysis"; required="requirements"
    def analyze(self,p):
        items=p.get("requirements",[])
        if not isinstance(items,list): return {"valid":False,"error":"requirements must be a list"}
        seen=set(); result=[]; duplicates=[]
        for i,x in enumerate(items):
            if not isinstance(x,dict) or not str(x.get("statement","")).strip(): continue
            statement=" ".join(str(x["statement"]).split()); key=statement.casefold()
            if key in seen: duplicates.append({"index":i,"statement":statement}); continue
            seen.add(key); result.append({"id":x.get("id",f"REQ-{len(result)+1:04d}"),
                "statement":statement,"type":x.get("type","functional"),
                "acceptance_criteria":x.get("acceptance_criteria",[])})
        return {"valid":True,"requirements":result,"duplicates":duplicates,"count":len(result)}

class ArchitectureAgent(StructuredAgent):
    agent_id="architecture"; role="architecture_review"; required="components"
    def analyze(self,p):
        comps=p.get("components",[])
        if not isinstance(comps,list): return {"valid":False,"error":"components must be a list"}
        names=[x.get("name","") for x in comps if isinstance(x,dict)]
        dup=sorted({n for n in names if n and names.count(n)>1}); known=set(names)
        graph={n:[] for n in known}; unknown=[]
        for x in comps:
            if not isinstance(x,dict): continue
            for d in x.get("depends_on",[]):
                if d not in known: unknown.append({"component":x.get("name"),"dependency":d})
                else: graph[x.get("name","")].append(d)
        visiting=set(); visited=set(); cycles=[]
        def dfs(n,path):
            if n in visiting: cycles.append(path+[n]); return
            if n in visited:return
            visiting.add(n)
            for v in graph.get(n,[]): dfs(v,path+[n])
            visiting.remove(n); visited.add(n)
        for n in graph: dfs(n,[])
        return {"valid":not(dup or unknown or cycles),"component_count":len(comps),
                "duplicate_components":dup,"unknown_dependencies":unknown,"dependency_cycles":cycles}

class DatabaseAgent(StructuredAgent):
    agent_id="database"; role="database_schema_review"; required="tables"
    def analyze(self,p):
        tables=p.get("tables",[])
        if not isinstance(tables,list): return {"valid":False,"error":"tables must be a list"}
        issues=[]; names=[]
        for t in tables:
            if not isinstance(t,dict): issues.append("table must be object"); continue
            name=t.get("name",""); names.append(name); cols=t.get("columns",[])
            cn=[c.get("name","") for c in cols if isinstance(c,dict)]
            if not name: issues.append("missing table name")
            if not cn: issues.append(f"{name}: no columns")
            if len(cn)!=len(set(cn)): issues.append(f"{name}: duplicate columns")
            if "id" not in cn: issues.append(f"{name}: id column not declared")
            for c in cols:
                if isinstance(c,dict) and not c.get("type"): issues.append(f"{name}.{c.get('name')}: missing type")
        if len(names)!=len(set(names)): issues.append("duplicate table names")
        return {"valid":not issues,"table_count":len(tables),"issues":issues}

class TestingAgent(StructuredAgent):
    agent_id="testing"; role="test_plan_analysis"; required="acceptance_criteria"
    def analyze(self,p):
        cs=p.get("acceptance_criteria",[])
        if not isinstance(cs,list): return {"valid":False,"error":"acceptance_criteria must be a list"}
        cases=[{"case_id":f"TC-{i+1:04d}","criterion":str(c),"type":"acceptance"}
               for i,c in enumerate(cs) if str(c).strip()]
        return {"valid":bool(cases),"test_cases":cases,"test_case_count":len(cases)}

class SecurityAgent(StructuredAgent):
    agent_id="security"; role="security_control_assessment"; required="security_controls"
    def analyze(self,p):
        controls=p.get("security_controls",{})
        if not isinstance(controls,dict): return {"valid":False,"error":"security_controls must be object"}
        required=("authentication","authorization","secret_management","audit_logging","input_validation","least_privilege")
        missing=[k for k in required if controls.get(k) is not True]
        return {"valid":not missing,"missing_or_unattested_controls":missing,
                "findings":[{"severity":"high","control":k} for k in missing],
                "note":"Attestation check only; not a vulnerability scan."}

class CodeReviewAgent(StructuredAgent):
    agent_id="code_review"; role="change_review"; required="change_summary"
    def analyze(self,p):
        s=str(p.get("change_summary","")).strip().lower(); flags=[]
        if any(k in s for k in ("auth","permission","credential","secret")): flags.append("security_sensitive")
        if any(k in s for k in ("migration","drop table","delete column")): flags.append("migration_review")
        if not p.get("changed_files"): flags.append("changed_files_missing")
        return {"valid":bool(s),"risk_flags":flags,"review_status":"manual_review_required" if flags else "preliminary"}

class DevOpsAgent(StructuredAgent):
    agent_id="devops"; role="deployment_plan_validation"; required="deployment"
    def analyze(self,p):
        d=p.get("deployment",{})
        if not isinstance(d,dict): return {"valid":False,"error":"deployment must be object"}
        required=("environment","artifact_digest","rollback_plan","health_checks")
        missing=[k for k in required if not d.get(k)]
        return {"valid":not missing and d.get("environment")!="production",
                "missing_fields":missing,"production_execution_allowed":False}

class ReliabilityAgent(StructuredAgent):
    agent_id="reliability"; role="reliability_signal_analysis"; required="signals"
    def analyze(self,p):
        s=p.get("signals",{})
        if not isinstance(s,dict): return {"valid":False,"error":"signals must be object"}
        alerts=[]
        for k,v in s.items():
            if isinstance(v,(int,float)) and k.endswith("_error_rate") and v>0.01: alerts.append({"metric":k,"value":v})
            if isinstance(v,(int,float)) and k.endswith("_availability") and v<0.999: alerts.append({"metric":k,"value":v})
        return {"valid":True,"alerts":alerts}

class PerformanceAgent(StructuredAgent):
    agent_id="performance"; role="performance_signal_analysis"; required="measurements"
    def analyze(self,p):
        m=p.get("measurements",{})
        if not isinstance(m,dict): return {"valid":False,"error":"measurements must be object"}
        findings=[]
        for k,v in m.items():
            if isinstance(v,(int,float)) and ((k.endswith("_latency_ms") and v>1000) or
               (k.endswith("_cpu_percent") and v>85) or (k.endswith("_memory_percent") and v>90)):
                findings.append({"metric":k,"value":v})
        return {"valid":True,"findings":findings}

class KnowledgeAgent(StructuredAgent):
    agent_id="knowledge"; role="knowledge_record_normalization"; required="records"
    def analyze(self,p):
        rs=p.get("records",[])
        if not isinstance(rs,list): return {"valid":False,"error":"records must be list"}
        out=[]
        for r in rs:
            if isinstance(r,dict) and str(r.get("title","")).strip():
                out.append({"title":" ".join(r["title"].split()),"kind":r.get("kind","note"),
                            "tags":sorted(set(r.get("tags",[]))),"source_ref":r.get("source_ref")})
        return {"valid":True,"records":out,"record_count":len(out)}

class MetaAgent(StructuredAgent):
    agent_id="meta_agent"; role="agent_performance_evaluation"; required="agent_metrics"
    def analyze(self,p):
        ms=p.get("agent_metrics",[])
        if not isinstance(ms,list): return {"valid":False,"error":"agent_metrics must be list"}
        out=[]
        for m in ms:
            if not isinstance(m,dict): continue
            flags=[]
            if isinstance(m.get("success_rate"),(int,float)) and m["success_rate"]<.95: flags.append("low_success_rate")
            if isinstance(m.get("failure_rate"),(int,float)) and m["failure_rate"]>.05: flags.append("high_failure_rate")
            out.append({"agent_id":m.get("agent_id"),"flags":flags,
                        "recommendation":"review_configuration" if flags else "retain"})
        return {"valid":True,"evaluations":out,"governance_mutation_allowed":False,
                "privilege_escalation_allowed":False}

class BackendAgent(StructuredAgent):
    agent_id="backend"; role="backend_change_plan"; required="api_changes"
    def analyze(self,p):
        xs=p.get("api_changes",[])
        if not isinstance(xs,list): return {"valid":False,"error":"api_changes must be list"}
        bad=[i for i,x in enumerate(xs) if not isinstance(x,dict) or not x.get("method") or not x.get("path")]
        return {"valid":not bad,"api_change_count":len(xs),"invalid_indexes":bad,"mode":"plan_validation_only"}

class FrontendAgent(StructuredAgent):
    agent_id="frontend"; role="frontend_change_plan"; required="ui_changes"
    def analyze(self,p):
        xs=p.get("ui_changes",[])
        if not isinstance(xs,list): return {"valid":False,"error":"ui_changes must be list"}
        bad=[i for i,x in enumerate(xs) if not isinstance(x,dict) or not x.get("component") or not x.get("behavior")]
        return {"valid":not bad,"ui_change_count":len(xs),"invalid_indexes":bad,"mode":"plan_validation_only"}

class APIEngineeringAgent(StructuredAgent):
    agent_id="api_engineering"; role="api_contract_validation"; required="operations"
    def analyze(self,p):
        xs=p.get("operations",[])
        if not isinstance(xs,list): return {"valid":False,"error":"operations must be list"}
        bad=[i for i,x in enumerate(xs) if not isinstance(x,dict) or not all(x.get(k) for k in ("method","path","response_schema"))]
        return {"valid":not bad,"operation_count":len(xs),"invalid_indexes":bad}

class InfrastructureAgent(StructuredAgent):
    agent_id="infrastructure"; role="infrastructure_plan_validation"; required="resources"
    def analyze(self,p):
        xs=p.get("resources",[])
        if not isinstance(xs,list): return {"valid":False,"error":"resources must be list"}
        risks=[i for i,x in enumerate(xs) if isinstance(x,dict) and x.get("public") is True and not x.get("justification")]
        return {"valid":not risks,"resource_count":len(xs),"public_resource_risks":risks}

class IntegrationAgent(StructuredAgent):
    agent_id="integration"; role="integration_contract_validation"; required="integrations"
    def analyze(self,p):
        xs=p.get("integrations",[])
        if not isinstance(xs,list): return {"valid":False,"error":"integrations must be list"}
        bad=[i for i,x in enumerate(xs) if not isinstance(x,dict) or not x.get("provider") or not x.get("contract_version")]
        return {"valid":not bad,"integration_count":len(xs),"invalid_indexes":bad}

class RefactoringAgent(StructuredAgent):
    agent_id="refactoring"; role="refactoring_safety_review"; required="refactor_plan"
    def analyze(self,p):
        plan=p.get("refactor_plan",{})
        if not isinstance(plan,dict): return {"valid":False,"error":"refactor_plan must be object"}
        missing=[k for k in ("baseline_tests","behavioral_contracts","rollback_plan") if plan.get(k) is not True]
        return {"valid":not missing,"missing_safeguards":missing,"safe_to_proceed":not missing}

def build_default_agents():
    return [RequirementsAgent(),ArchitectureAgent(),DatabaseAgent(),BackendAgent(),
            FrontendAgent(),APIEngineeringAgent(),InfrastructureAgent(),IntegrationAgent(),
            RefactoringAgent(),TestingAgent(),SecurityAgent(),CodeReviewAgent(),
            DevOpsAgent(),ReliabilityAgent(),PerformanceAgent(),KnowledgeAgent(),MetaAgent()]
