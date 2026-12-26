"""AURORA Engineering Execution (Phase 4+5 kernel): isolated workspace, gateway code generation, sandboxed checks,
independent result verification and the durable workflow definition. No backend imports (ADR-0008)."""
from .codegen import (CHANGESET_SCHEMA, CODEGEN_AGENT_ID, CODEGEN_AGENT_REF, CODEGEN_AGENT_VERSION, CODEGEN_PROMPT_VERSION,
                      CODEGEN_PURPOSE, CodegenContext, CodegenError, FileChange, GatewayCodingWorker, GenerationResult,
                      SourceFiles, build_unified_diff, parse_changeset, read_source_files)
from .profiles import PROFILES, ExecutionProfile, ProfileUnavailable, get_profile, profile_json
from .result_verifier import (RESULT_VERIFIER_ID, RESULT_VERIFIER_PRINCIPAL, ResultVerification, VerifierRefused,
                              verify_result)
from .runner import CheckResult, ChecksOutcome, parse_unittest_counts, run_checks
from .sandbox import (ExecutionCancelled, ProfileSandbox, docker_probe, kill_execution_containers)
from .scope import PlanScopeError, plan_coverage, scope_from_plan
from .workflow import EXECUTION_WORKFLOW_NAME, engineering_execution_workflow
from .workspace import PreparedWorkspace, WorkspaceError, cleanup, finalize_result, prepare_workspace

__all__ = [n for n in dir() if not n.startswith("_") and n not in ("codegen", "profiles", "result_verifier", "runner", "sandbox", "scope", "workflow", "workspace")]
