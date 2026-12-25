import hmac, json, logging, asyncio, io, zipfile, re, csv, hashlib, secrets, smtplib
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Literal
from email.message import EmailMessage
from fastapi import FastAPI, Depends, HTTPException, Query, Request, Form
from fastapi.responses import Response, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy.orm import Session
from sqlalchemy import func, text, or_
from sqlalchemy.exc import IntegrityError
import jwt
from jwt import InvalidTokenError
from app.config import settings, validate_production_settings
from app.db import Base, engine, get_db, SessionLocal
from app.models import User, Company, Membership, Department, Agent, Task, AuditLog, Customer, Project, Product, FinanceEntry, KnowledgeDocument, AutomationRule, AgentExecution, TaskComment, Notification, AICEOPlanApproval, RevokedToken, PasswordResetToken, MembershipInvitation, SoftwareProject, SoftwareTask, SoftwareTaskRun, SoftwareTaskRunEvent, SoftwareRepairAttempt, SoftwareRepairCycleReport, AuthSession
from app.security import hash_password, verify_password, make_token
from app.finance_utils import finance_totals_by_currency
from app.auth_rate_limit import LoginRateLimiter
from app.software_run_lifecycle import transition_run, record_run_event
from app.software_quality_metrics import summarize_runs
from app.observability import configure_logging, PrometheusMiddleware, metrics_response
from app.security_headers import SecurityHeadersMiddleware
from app.mfa import (MFAConfigurationError, generate_totp_secret, encrypt_totp_secret, decrypt_totp_secret, provisioning_uri, verify_totp)
from app.iam import authorize, effective_permissions
from app.problem import ProblemError, install_problem_handling
from app import task_lifecycle as lifecycle
from app.ai_gateway_service import build_gateway, gateway_http_error, provenance_summary
from app.ai_api import create_ai_router
from app.ai_governance_api import create_ai_governance_router, create_ai_platform_router
from app.outbox_admin_api import create_outbox_admin_router
from aurora.ai_gateway.contracts import AIRequest, GatewayDenied, Message, Principal
from aurora.retrieval import Classification
from app.enterprise_core import TenantContext, append_audit_event, build_company_permission, set_rls_org
from app.rls_system import mark_system, set_rls_user, system_scope
from app.enterprise_api import create_router as create_enterprise_router
from app.tasks_api import create_tasks_router
from app.agent_executions_api import create_agent_executions_router
from app.task_records_api import create_task_records_router
from app.kill_switch_api import create_kill_switch_router
from app.engineering_api import create_engineering_router
from app.engineering_execution_api import create_engineering_execution_router
from app.factory_api import create_factory_router
from app.oidc_api import create_oidc_router
from app.metrics import register_db_gauges
from app.legacy_deprecation import install_legacy_agent_run_deprecation, record_legacy_agent_run_call
from app.agent_kernel import AgentKernel, get_agent_kernel

log = logging.getLogger(__name__)

configure_logging()
register_db_gauges()   # outbox backlog + kill-switch gauges, computed at scrape time (app/metrics.py)
validate_production_settings()
app = FastAPI(title=settings.app_name, version="2.53.0")
app.add_middleware(PrometheusMiddleware)
install_legacy_agent_run_deprecation(app)

login_rate_limiter = LoginRateLimiter(max_attempts=5, window_seconds=60)
reset_rate_limiter = LoginRateLimiter(max_attempts=3, window_seconds=900)
oidc_rate_limiter = LoginRateLimiter(max_attempts=10, window_seconds=60)

# Single-process lightweight scheduler. For multi-worker/production deployments,
# replace with a durable queue/worker and database-level idempotency constraints.
_scheduler_task = None


def process_overdue_notifications() -> int:
    """Create one in-app overdue notification per recipient/task (best-effort dedupe)."""
    db = mark_system(SessionLocal(), "overdue_notifications")   # scans every tenant: explicit system scope (docs/01-architecture/data-architecture/STRICT_RLS.md)
    created = 0
    try:
        now = datetime.now(timezone.utc)
        tasks = db.query(Task).filter(Task.due_at.is_not(None)).filter(
            Task.status.notin_(["completed", "rejected"])
        ).all()
        for task in tasks:
            due = task.due_at
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
            if due >= now:
                continue
            recipients = {m.user_id for m in db.query(Membership).filter(
                Membership.company_id == task.company_id,
                Membership.role.in_(["owner", "admin"])
            ).all()}
            if task.assigned_to:
                recipients.add(task.assigned_to)
            marker = f"[overdue-task:{task.id}]"
            for recipient in recipients:
                already = db.query(Notification.id).filter(
                    Notification.company_id == task.company_id,
                    Notification.user_id == recipient,
                    Notification.body.contains(marker)
                ).first()
                if already:
                    continue
                db.add(Notification(
                    company_id=task.company_id, user_id=recipient,
                    title="مهمة متأخرة",
                    body=f"المهمة «{task.title}» تجاوزت موعدها. {marker}"
                ))
                created += 1
        if created:
            db.commit()
        else:
            db.rollback()
        return created
    except Exception:
        db.rollback()
        log.exception("Overdue notification sweep failed")
        return 0
    finally:
        db.close()


async def _scheduler_loop():
    while True:
        # Keep DB work off the event loop.
        await asyncio.to_thread(process_overdue_notifications)
        await asyncio.sleep(60)


@app.on_event("startup")
async def start_lightweight_scheduler():
    global _scheduler_task
    if settings.environment.lower() != "production" and _scheduler_task is None:
        _scheduler_task = asyncio.create_task(_scheduler_loop())


@app.on_event("startup")
def check_rls_role_on_startup():
    from app.enterprise_core import enforce_rls_role
    from app.db import engine
    enforce_rls_role(engine, settings.environment)  # raises in production if the role bypasses RLS


@app.on_event("shutdown")
async def stop_lightweight_scheduler():
    global _scheduler_task
    if _scheduler_task is not None:
        _scheduler_task.cancel()
        try:
            await _scheduler_task
        except asyncio.CancelledError:
            pass
        _scheduler_task = None
app.add_middleware(CORSMiddleware, allow_origins=[x.strip() for x in settings.cors_origins.split(",") if x.strip()],
                   allow_credentials=True, allow_methods=["GET","POST","PATCH","DELETE","OPTIONS"],
                   allow_headers=["Authorization","Content-Type","Idempotency-Key"],
                   expose_headers=["X-Correlation-ID","Idempotent-Replay"])
app.add_middleware(
    SecurityHeadersMiddleware,
    production=settings.environment.lower() in {"production", "prod"},
)
if settings.environment.lower() in {"production", "prod"}:
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=[host.strip() for host in settings.trusted_hosts.split(",") if host.strip()],
    )
# Enterprise core (/api/v1): RFC 9457 errors + correlation IDs, then the tenant-scoped router.
install_problem_handling(app)
# Schema is managed through Alembic migrations; never mutate production schema on import.
oauth = OAuth2PasswordBearer(tokenUrl="/api/auth/login")
ROLES = ("owner", "admin", "manager", "operator", "viewer")
PRIORITIES = ("low", "medium", "high", "urgent")

class Bootstrap(BaseModel):
    setup_token: str = Field(min_length=16, max_length=512)
    company_name: str = Field(min_length=2, max_length=200)
    owner_email: EmailStr
    owner_password: str = Field(min_length=12, max_length=256)
    owner_full_name: str = Field(min_length=2, max_length=160)
class CompanyIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
class TaskIn(BaseModel):
    title: str = Field(min_length=2, max_length=240)
    description: str = Field(default="", max_length=10000)
    action_directive: str | None = Field(default=None, max_length=16000)
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
    assigned_to: int | None = None
    due_at: datetime | None = None
class TaskPatch(BaseModel):
    title: str | None = Field(default=None, min_length=2, max_length=240)
    description: str | None = Field(default=None, max_length=10000)
    action_directive: str | None = Field(default=None, max_length=16000)
    priority: Literal["low", "medium", "high", "urgent"] | None = None
    assigned_to: int | None = None
    due_at: datetime | None = None
class GoalIn(BaseModel):
    goal: str = Field(min_length=5, max_length=3000)
class PlanTaskIn(BaseModel):
    title: str = Field(min_length=2, max_length=240)
    description: str = Field(default="", max_length=10000)
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
class PlanApproveIn(BaseModel):
    request_id: str = Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")
    goal: str = Field(min_length=5, max_length=3000)
    tasks: list[PlanTaskIn] = Field(min_length=1, max_length=10)
class AgentTaskAssignmentIn(BaseModel):
    agent_id: int = Field(gt=0)
    task_ids: list[int] = Field(min_length=1, max_length=50)

    @field_validator("task_ids")
    @classmethod
    def task_ids_must_be_unique(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("task_ids must not contain duplicates")
        return value

class PasswordResetRequestIn(BaseModel):
    email: EmailStr

class PasswordResetConfirmIn(BaseModel):
    token: str = Field(min_length=32, max_length=200)
    new_password: str = Field(min_length=12, max_length=256)

class MemberIn(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=160)
    password: str = Field(min_length=12, max_length=256)
    role: Literal["admin", "manager", "operator", "viewer"] = "viewer"
class RolePatch(BaseModel):
    role: Literal["admin", "manager", "operator", "viewer"]
class MemberStatusPatch(BaseModel):
    is_active: bool

class InvitationIn(BaseModel):
    email: EmailStr
    role: Literal["admin", "manager", "operator", "viewer"] = "viewer"   # owner is never invitable (ownership only via transfer)
    expires_in_hours: int = Field(default=168, ge=1, le=720)

class InvitationAcceptIn(BaseModel):
    token: str = Field(min_length=32, max_length=200)

class OwnershipTransferIn(BaseModel):
    target_user_id: int = Field(gt=0)
    confirm_company_name: str = Field(min_length=2, max_length=200)
class DepartmentIn(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    description: str = Field(default="", max_length=3000)
class AgentIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    purpose: str = Field(default="", max_length=3000)
    allowed_tools: list[Literal["task.read", "task.create", "plan.generate"]] = ["task.read", "plan.generate"]
    department_id: int | None = None
class AgentRunIn(BaseModel):
    goal: str = Field(min_length=5, max_length=3000)

class SoftwareProjectIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    objective: str = Field(default="", max_length=10000)
    requirements: list[str] = Field(default_factory=list, max_length=100)

class SoftwareTaskIn(BaseModel):
    title: str = Field(min_length=2, max_length=240)
    description: str = Field(default="", max_length=10000)
    role: Literal["cto", "analyst", "architect", "frontend", "backend", "database", "reviewer", "qa", "devsecops", "devops", "sre"] = "backend"
    priority: Literal["low", "medium", "high", "critical"] = "medium"

class SoftwareTaskPatch(BaseModel):
    status: Literal["backlog", "in_progress", "blocked", "done"]

class SoftwareTaskRunIn(BaseModel):
    request_id: str = Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")

class SoftwareRepairAttemptIn(BaseModel):
    run_id: str = Field(min_length=1, max_length=100)
    attempt: int = Field(ge=1, le=10000)
    outcome: Literal["improved", "still_passing", "not_fixed", "regressed", "unverified"] = "unverified"
    before_fingerprint: str | None = Field(default=None, max_length=128)
    after_fingerprint: str | None = Field(default=None, max_length=128)
    estimated_cost_usd: float | None = Field(default=None, ge=0, le=1000000)
    evidence: dict = Field(default_factory=dict)

class SoftwareRepairCycleReportIn(BaseModel):
    cycle_result: dict

class SoftwareTaskRunApproval(BaseModel):
    approval_note: str = Field(min_length=5, max_length=1000)

SOFTWARE_ROLES = {"owner", "admin", "manager"}

def software_project_json(p):
    return {"id": p.id, "name": p.name, "objective": p.objective, "status": p.status, "requirements": json.loads(p.requirements_json or "[]"), "created_by": p.created_by, "created_at": p.created_at.isoformat(), "updated_at": p.updated_at.isoformat()}

def software_task_json(t):
    return {"id": t.id, "project_id": t.project_id, "title": t.title, "description": t.description, "role": t.role, "status": t.status, "priority": getattr(t, "priority", "medium"), "dependencies": json.loads(getattr(t, "dependencies_json", "[]") or "[]"), "created_by": t.created_by, "created_at": t.created_at.isoformat(), "updated_at": t.updated_at.isoformat()}

def current_user(token: str = Depends(oauth), db: Session = Depends(get_db)):
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        uid = int(payload["sub"])
        token_id = str(payload["jti"])
        session_claim = payload.get("sid")
        token_version = int(payload.get("tv", 0))
        expires_at = datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc)
    except (InvalidTokenError, KeyError, TypeError, ValueError, OverflowError):
        raise HTTPException(401, "انتهت صلاحية الجلسة أو أن رمز الدخول غير صالح")
    if db.get(RevokedToken, token_id) is not None:
        raise HTTPException(401, "تم إبطال الجلسة. سجّل الدخول مجددًا")
    session_record = db.get(AuthSession, str(token_id))
    if session_claim is not None and (
        session_record is None or session_record.user_id != uid or session_claim != token_id
    ):
        raise HTTPException(401, "سجل الجلسة غير موجود أو غير صالح")
    if session_record is not None:
        session_expiry = session_record.expires_at
        if session_expiry.tzinfo is None:
            session_expiry = session_expiry.replace(tzinfo=timezone.utc)
        if session_record.revoked_at is not None or session_expiry <= datetime.now(timezone.utc):
            raise HTTPException(401, "تم إبطال الجلسة أو انتهت صلاحيتها")
    user = db.get(User, uid)
    if not user or not user.is_active:
        raise HTTPException(401, "الحساب غير نشط أو غير موجود")
    if token_version != int(user.token_version or 0):
        raise HTTPException(401, "تم إبطال الجلسة. سجّل الدخول مجددًا")
    set_rls_user(db, user.id)   # strict RLS: the authenticated user may read ITS OWN memberships (docs/01-architecture/data-architecture/STRICT_RLS.md)
    return user

def get_membership(company_id: int, user: User, db: Session):
    membership = db.query(Membership).filter_by(company_id=company_id, user_id=user.id).first()
    if not membership:
        raise HTTPException(404, "الشركة غير موجودة")
    if membership.status != "active":   # 10d: suspended in THIS company -> fail closed
        raise HTTPException(403, "ليست لديك الصلاحية المطلوبة")
    return membership

def require_company(company_id: int, roles: tuple[str, ...], user: User, db: Session):
    membership = get_membership(company_id, user, db)
    if membership.role not in roles:
        raise HTTPException(403, "ليست لديك الصلاحية المطلوبة")
    return membership

# Software factory routes (increment 7): IAM permission engine + RLS-scoped session (app.enterprise_core).
# `software.read` = every member; `software.write` = owner/admin/manager (the former SOFTWARE_ROLES).
_company_permission = build_company_permission(
    current_user, not_found_detail="الشركة غير موجودة", denied_detail="ليست لديك الصلاحية المطلوبة")
software_read = _company_permission("software.read")
software_write = _company_permission("software.write")

# Tasks family (increment 8): same engine. tasks.read = every member; tasks.create/tasks.update = owner/admin/manager/operator
# (the former operator-inclusive gate); tasks.approve and tasks.manage = owner/admin/manager. `tasks.manage` is new:
# the legacy delete/planning/agent-executions gate includes manager, which `tasks.delete` (owner/admin) does not.
tasks_read = _company_permission("tasks.read")
tasks_create = _company_permission("tasks.create")
tasks_update = _company_permission("tasks.update")
tasks_approve = _company_permission("tasks.approve")
tasks_manage = _company_permission("tasks.manage")

# Finance + CRM (increment 9): same engine. crm.* guards customers (read = every member, write = owner/admin/manager/operator,
# delete = owner/admin/manager: NEW, the legacy delete gate excludes operator who has crm.write); projects.* and products.*
# (products.* NEW) = read: every member, write/delete: owner/admin/manager; finance.read = owner/admin/manager, finance.write = owner/admin.
crm_read = _company_permission("crm.read")
crm_write = _company_permission("crm.write")
crm_delete = _company_permission("crm.delete")
projects_read = _company_permission("projects.read")
projects_write = _company_permission("projects.write")
projects_delete = _company_permission("projects.delete")
products_read = _company_permission("products.read")
products_write = _company_permission("products.write")
products_delete = _company_permission("products.delete")
finance_read = _company_permission("finance.read")
finance_write = _company_permission("finance.write")

# Members family (increment 10a): members.read = owner/admin/manager; members.manage = owner/admin; members.manage_admin = owner
# (checked inside the handlers via ctx.require_audited where the legacy code compared `actor.role != "owner"`);
# members.suspend (status) and company.transfer_ownership (transfer) are NEW and owner-only, exactly the legacy gate.
members_read = _company_permission("members.read")
members_manage = _company_permission("members.manage")
members_suspend = _company_permission("members.suspend")
ownership_transfer = _company_permission("company.transfer_ownership")

def refuse_legacy_run_if_killed(db, kernel, company_id, actor_id, agent_id, route):
    """Kill switch for the legacy (non-kernel) agent routes: same switches and same refusal code as the governed
    route, checked before anything runs. The refusal is audited and committed; nothing else is written."""
    scope = kernel.kill_switch_scope(db, company_id)
    if scope is None:
        return
    audit(db, company_id, actor_id, "agent.legacy_run_refused", "agent", agent_id,
          {"code": "kill_switch_active", "scope": scope, "route": route})
    db.commit()
    raise HTTPException(409, {"code": "kill_switch_active",
                              "message": "A kill switch is active; agent runs are stopped"})


def _scope_audit_org(db, company_id):
    """audit_logs is FORCE-RLS (migration 0043): the row must be inserted under ITS OWN company's scope, also for the
    require_company()-style handlers that never opened a tenant context. Pending rows belong to the previous scope, so
    they are flushed before the scope changes. System sessions (workers) carry their own explicit scope."""
    if db.info.get("rls_system") or db.info.get("rls_org_id") == str(company_id):
        return
    db.flush()
    set_rls_org(db, company_id)


def _clear_rls_org(db):
    db.info.pop("rls_org_id", None)
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT set_config('app.current_org_id', '', true)"))


def audit(db, company_id, actor_id, action, entity_type, entity_id, details=None):
    _scope_audit_org(db, company_id)
    db.add(AuditLog(company_id=company_id, actor_user_id=actor_id, action=action,
                    entity_type=entity_type, entity_id=str(entity_id),
                    details=json.dumps(details or {}, ensure_ascii=False, default=str)))


def audit_user_security_event(db, user_id: int, action: str, details=None):
    """Write a security event to each tenant audit stream the user belongs to."""
    set_rls_user(db, user_id)   # user_id comes from verified credentials; strict RLS lets it see only its own rows
    memberships = db.query(Membership).filter(Membership.user_id == user_id).all()
    for membership in memberships:
        audit(db, membership.company_id, user_id, action, "user", user_id, details)
    if memberships:
        db.flush()              # each row is written under its own company's scope, then the scope is dropped again
        _clear_rls_org(db)

def task_json(x):
    return {"id":x.id,"title":x.title,"description":x.description,"action_directive":x.action_directive,"status":x.status,
            "priority":x.priority,"created_by":x.created_by,"assigned_to":x.assigned_to,"assigned_agent_id":x.assigned_agent_id,
            "due_at":x.due_at.isoformat() if x.due_at else None,
            "created_at":x.created_at.isoformat() if x.created_at else None,
            "updated_at":x.updated_at.isoformat() if x.updated_at else None}

def _gateway_kernel():
    """The agent kernel the gateway reads its emergency-stop state from (honours test dependency overrides)."""
    return app.dependency_overrides.get(get_agent_kernel, get_agent_kernel)()


def _gateway(db):
    return build_gateway(db, kernel_provider=_gateway_kernel)


PLAN_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["tasks"], "properties": {
    "tasks": {"type": "array", "minItems": 1, "maxItems": 10, "items": {
        "type": "object", "additionalProperties": False, "required": ["title", "description", "priority"],
        "properties": {"title": {"type": "string", "minLength": 2, "maxLength": 400},
                       "description": {"type": "string", "maxLength": 10000},
                       "priority": {"type": "string", "enum": ["low", "medium", "high", "urgent"]}}}}}}


def make_plan_ex(goal: str, purpose: str = "", allowed_tools: list[str] | None = None, *, db=None,
                 company_id: int | None = None, user_id: int | None = None):
    """Create a purpose-specific plan, constrained by the agent tool allowlist.

    Returns (tasks, source, info). The model is reached ONLY through the AI Gateway (tenant policy, classification,
    PII redaction, injection screening, emergency stop and budgets apply). Any refusal or provider failure keeps the
    deterministic local plan: source "local_fallback" and info["reason"] = the gateway code. Without a tenant context
    (company_id/user_id) the gateway is never called."""
    allowed_tools = allowed_tools or []
    role_context = purpose.strip() or "General business operations"
    tool_context = ", ".join(allowed_tools) if allowed_tools else "no tools"
    info: dict = {"reason": "no_tenant_context", "request_id": None, "provenance": None}
    if company_id is not None and user_id is not None:
        try:
            gw = _gateway(db)
            result = gw.infer(AIRequest(
                principal=Principal("user", str(user_id), str(company_id)), tenant_id=str(company_id), purpose="planning",
                messages=(Message("system", f"You are a specialized business agent. Purpose: {role_context}. Allowed tools: {tool_context}. Return JSON only: {{\"tasks\":[{{\"title\":\"...\",\"description\":\"...\",\"priority\":\"low|medium|high|urgent\"}}]}}. Create 3-7 specific actionable tasks directly tied to the goal and the agent purpose. Do not claim to execute external tools; only propose tasks.", True),
                          Message("user", goal, False)),
                declared_classification=Classification.INTERNAL, output_schema=PLAN_SCHEMA,
                output_schema_name="aurora_plan", max_output_tokens=2048, temperature=0.2,
                timeout_seconds=25.0, required_capabilities=frozenset({"text", "structured_output"})))
            rows = (result.structured or {}).get("tasks")
            if not isinstance(rows, list) or not 1 <= len(rows) <= 10:
                raise ValueError("The model response must contain a tasks list with 1-10 items")
            valid = []
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("title"), str) or len(row["title"].strip()) < 2:
                    raise ValueError("Invalid task item in model response")
                priority = row.get("priority", "medium")
                if priority not in PRIORITIES: priority = "medium"
                valid.append({"title":row["title"].strip()[:240],"description":str(row.get("description", ""))[:10000],"priority":priority})
            prov = provenance_summary(result.provenance)
            return valid, prov.get("provider") or "ai_gateway", {"reason": None, "request_id": result.request_id, "provenance": prov}
        except GatewayDenied as exc:
            info = {"reason": exc.code, "request_id": exc.request_id, "provenance": None}
            log.info("AI planning refused by the gateway (%s); using goal-aware local fallback", exc.code)
        except Exception as exc:
            info = {"reason": "plan_invalid", "request_id": None, "provenance": None}
            log.warning("AI planning failed; using goal-aware local fallback (%s)", type(exc).__name__)
    tasks = [
        {"title":f"[{role_context[:60]}] تحديد معايير نجاح: {goal[:120]}","description":f"حوّل الهدف إلى نتيجة قابلة للقياس وفق تخصص الوكيل ({role_context})، مع الالتزام بالأدوات المتاحة: {tool_context}. الهدف: {goal}","priority":"high"},
        {"title":"تقسيم الهدف إلى مخرجات قابلة للتسليم","description":f"تخصص الوكيل: {role_context}. حدّد المخرجات الأساسية اللازمة لتحقيق: {goal}","priority":"high"},
        {"title":"تنفيذ أصغر تجربة قابلة للتحقق","description":f"تخصص الوكيل: {role_context}. نفّذ تجربة أولية مرتبطة مباشرة بالهدف: {goal}","priority":"medium"},
        {"title":"قياس النتائج وتحسين الخطة","description":f"تخصص الوكيل: {role_context}. قارن النتائج بمعايير النجاح الخاصة بالهدف: {goal}","priority":"medium"}]
    return tasks, "local_fallback", info


def make_plan(goal: str, purpose: str = "", allowed_tools: list[str] | None = None, *, db=None,
              company_id: int | None = None, user_id: int | None = None):
    """(tasks, source) view of make_plan_ex."""
    tasks, source, _ = make_plan_ex(goal, purpose, allowed_tools, db=db, company_id=company_id, user_id=user_id)
    return tasks, source

@app.get("/api/companies/{company_id}/software-projects")
def list_software_projects(company_id: int, ctx: TenantContext = Depends(software_read)):
    user, db = ctx.user, ctx.db
    rows = db.query(SoftwareProject).filter_by(company_id=company_id).order_by(SoftwareProject.updated_at.desc()).limit(100).all()
    return {"items": [software_project_json(x) for x in rows]}

@app.post("/api/companies/{company_id}/software-projects", status_code=201)
def create_software_project(company_id: int, body: SoftwareProjectIn, ctx: TenantContext = Depends(software_write)):
    user, db = ctx.user, ctx.db
    row = SoftwareProject(company_id=company_id, name=body.name.strip(), objective=body.objective.strip(), requirements_json=json.dumps([x.strip() for x in body.requirements if x.strip()], ensure_ascii=False), created_by=user.id)
    db.add(row); db.flush(); audit(db, company_id, user.id, "software_project.created", "software_project", row.id, {"name": row.name}); db.commit(); db.refresh(row)
    return software_project_json(row)

@app.get("/api/companies/{company_id}/software-projects/{project_id}/tasks")
def list_software_tasks(company_id: int, project_id: int, ctx: TenantContext = Depends(software_read)):
    user, db = ctx.user, ctx.db
    project = db.query(SoftwareProject).filter_by(id=project_id, company_id=company_id).first()
    if not project: raise HTTPException(404, "المشروع البرمجي غير موجود")
    rows = db.query(SoftwareTask).filter_by(company_id=company_id, project_id=project_id).order_by(SoftwareTask.created_at.desc()).limit(200).all()
    return {"items": [software_task_json(x) for x in rows]}

@app.post("/api/companies/{company_id}/software-projects/{project_id}/plan", status_code=201)
def generate_software_plan(company_id: int, project_id: int, ctx: TenantContext = Depends(software_write)):
    """Create an auditable starter task plan; this does not execute code or call an LLM."""
    user, db = ctx.user, ctx.db
    project = db.query(SoftwareProject).filter_by(id=project_id, company_id=company_id).first()
    if not project:
        raise HTTPException(404, "المشروع البرمجي غير موجود")
    existing = db.query(SoftwareTask.id).filter_by(company_id=company_id, project_id=project_id).first()
    if existing:
        raise HTTPException(409, "يحتوي المشروع على مهام بالفعل؛ لن تُنشأ خطة مكررة. احذف المهام أو راجع القائمة الحالية أولًا.")
    objective = (project.objective or "").strip() or project.name
    try:
        requirements = json.loads(project.requirements_json or "[]")
    except (TypeError, ValueError):
        requirements = []
    req_text = "؛ ".join(str(x).strip() for x in requirements if str(x).strip())
    scope = f" المتطلبات المسجلة: {req_text}." if req_text else " لم تُسجل متطلبات تفصيلية بعد؛ وثّقها أثناء التحليل."
    # Local dependency-aware starter plan. Dependencies refer to task IDs after insertion.
    plan = [
        ("analyst", "تحليل المتطلبات ومعايير القبول", f"حلّل هدف المشروع: {objective}.{scope} حدّد المستخدمين، حالات الاستخدام، القيود، ومعايير قبول قابلة للاختبار.", "critical", []),
        ("cto", "تحديد النطاق والمخاطر التقنية", f"راجع الهدف والمتطلبات: {objective}. حدّد الافتراضات والمخاطر والقرارات التي تتطلب موافقة بشرية، ثم اقترح نطاق الإصدار الأول.", "high", [1]),
        ("architect", "تصميم المعمارية والتكاملات", "اعتمادًا على نتائج تحليل المتطلبات، وثّق مكونات النظام وحدودها وتدفقات البيانات وواجهات التكامل وخيارات التقنية مع مبرراتها.", "high", [1, 2]),
        ("database", "تصميم البيانات والترحيلات", "صمّم الكيانات والعلاقات والقيود والفهارس وسياسة الترحيل والتراجع، مع مراعاة عزل بيانات الشركات.", "high", [3]),
        ("backend", "تنفيذ واجهات وخدمات الخلفية", "نفّذ واجهات API والتحقق من المدخلات والصلاحيات ومعالجة الأخطاء والتسجيل، وفق التصميم المعتمد.", "high", [3, 4]),
        ("frontend", "تنفيذ واجهة المستخدم", "نفّذ تدفقات الواجهة وحالات التحميل والخطأ والفراغ، واربطها بالواجهات الخلفية مع مراعاة الوصولية.", "medium", [3, 5]),
        ("qa", "اختبارات الوظائف والتكامل", "اكتب اختبارات للوحدات والتكامل والصلاحيات والحالات الحدّية، وشغّلها وسجّل النتائج الفعلية دون افتراض النجاح.", "critical", [5, 6]),
        ("devsecops", "مراجعة الأمان والجاهزية للإصدار", "راجع إدارة الأسرار والتحقق من الصلاحيات وعزل المستأجرين والاعتماديات والسجلات، ثم وثّق العيوب وموانع الإطلاق.", "critical", [4, 5, 6, 7]),
    ]
    rows = []
    for index, (role, title, description, priority, dependency_indexes) in enumerate(plan, start=1):
        row = SoftwareTask(company_id=company_id, project_id=project_id, title=f"{index}. {title}", description=description + f"\n\nترتيب الخطة: المهمة {index} من {len(plan)}؛ راجع مخرجات المهام السابقة قبل إتمام هذه المهمة.", role=role, priority=priority, dependencies_json="[]", created_by=user.id)
        db.add(row)
        rows.append((row, dependency_indexes))
    db.flush()
    for row, dependency_indexes in rows:
        row.dependencies_json = json.dumps([rows[i-1][0].id for i in dependency_indexes], ensure_ascii=False)
    project.status = "planned"
    db.flush()
    audit(db, company_id, user.id, "software_project.plan_generated", "software_project", project.id, {"task_count": len(rows), "planner": "dependency_aware_template_v2"})
    db.commit()
    for row, _ in rows:
        db.refresh(row)
    return {"project_id": project.id, "planner": "dependency_aware_template_v2", "executed": False, "items": [software_task_json(row) for row, _ in rows], "message": "أُنشئت خطة محلية مع أولويات واعتماديات. لم يُستخدم نموذج ذكاء اصطناعي ولم يُنفذ أي كود."}

@app.post("/api/companies/{company_id}/software-projects/{project_id}/tasks", status_code=201)
def create_software_task(company_id: int, project_id: int, body: SoftwareTaskIn, ctx: TenantContext = Depends(software_write)):
    user, db = ctx.user, ctx.db
    project = db.query(SoftwareProject).filter_by(id=project_id, company_id=company_id).first()
    if not project: raise HTTPException(404, "المشروع البرمجي غير موجود")
    row = SoftwareTask(company_id=company_id, project_id=project_id, title=body.title.strip(), description=body.description.strip(), role=body.role, priority=body.priority, created_by=user.id)
    db.add(row); db.flush(); audit(db, company_id, user.id, "software_task.created", "software_task", row.id, {"project_id": project_id, "role": body.role}); db.commit(); db.refresh(row)
    return software_task_json(row)

@app.patch("/api/companies/{company_id}/software-projects/{project_id}/tasks/{task_id}")
def update_software_task(company_id: int, project_id: int, task_id: int, body: SoftwareTaskPatch, ctx: TenantContext = Depends(software_write)):
    user, db = ctx.user, ctx.db
    row = db.query(SoftwareTask).filter_by(id=task_id, company_id=company_id, project_id=project_id).first()
    if not row: raise HTTPException(404, "مهمة المشروع البرمجي غير موجودة")
    if body.status == "done":
        dependency_ids = json.loads(row.dependencies_json or "[]")
        if dependency_ids:
            unfinished = db.query(SoftwareTask.id).filter(SoftwareTask.company_id == company_id, SoftwareTask.project_id == project_id, SoftwareTask.id.in_(dependency_ids), SoftwareTask.status != "done").first()
            if unfinished:
                raise HTTPException(409, "لا يمكن إكمال المهمة قبل إكمال المهام المعتمدة عليها")
    row.status = body.status; audit(db, company_id, user.id, "software_task.status_changed", "software_task", row.id, {"status": body.status}); db.commit(); db.refresh(row)
    return software_task_json(row)

@app.post("/api/companies/{company_id}/software-projects/{project_id}/tasks/{task_id}/runs", status_code=201)
def request_software_task_run(company_id: int, project_id: int, task_id: int, body: SoftwareTaskRunIn, ctx: TenantContext = Depends(software_write)):
    """Create an auditable run request. No shell, code, or deployment is executed by this API."""
    user, db = ctx.user, ctx.db
    project = db.query(SoftwareProject).filter_by(id=project_id, company_id=company_id).first()
    task = db.query(SoftwareTask).filter_by(id=task_id, project_id=project_id, company_id=company_id).first()
    if not project or not task:
        raise HTTPException(404, "المشروع أو المهمة غير موجودة")
    existing = db.query(SoftwareTaskRun).filter_by(company_id=company_id, request_id=body.request_id).first()
    if existing:
        if existing.project_id != project_id or existing.task_id != task_id or existing.requested_by != user.id:
            raise HTTPException(409, "معرّف الطلب مستخدم لطلب تنفيذ مختلف")
        return software_run_json(existing)
    try:
        dependency_ids = json.loads(task.dependencies_json or "[]")
    except (ValueError, TypeError):
        raise HTTPException(409, "تعذر قراءة اعتماديات المهمة")
    if dependency_ids:
        unfinished = db.query(SoftwareTask.id).filter(SoftwareTask.company_id == company_id, SoftwareTask.project_id == project_id, SoftwareTask.id.in_(dependency_ids), SoftwareTask.status != "done").first()
        if unfinished:
            raise HTTPException(409, "لا يمكن طلب التنفيذ قبل إكمال المهام المعتمدة عليها")
    row = SoftwareTaskRun(company_id=company_id, project_id=project_id, task_id=task_id, request_id=body.request_id, requested_by=user.id, status="awaiting_approval", execution_mode="isolated_worker_required")
    db.add(row)
    try:
        # The unique (company_id, request_id) constraint is the final authority
        # under concurrent requests; the pre-insert lookup alone is not enough.
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.query(SoftwareTaskRun).filter_by(
            company_id=company_id, request_id=body.request_id
        ).first()
        if existing is None:
            raise HTTPException(409, "تعذر تسجيل طلب التنفيذ؛ أعد المحاولة")
        if (existing.project_id != project_id or existing.task_id != task_id
                or existing.requested_by != user.id):
            raise HTTPException(409, "معرّف الطلب مستخدم لطلب تنفيذ مختلف")
        return software_run_json(existing)
    audit(db, company_id, user.id, "software_task.run_requested", "software_task_run", row.id, {"project_id": project_id, "task_id": task_id, "status": row.status})
    record_run_event(db, row, "run_requested", actor_user_id=user.id, to_status=row.status, details={"task_id": task_id})
    db.commit(); db.refresh(row)
    return software_run_json(row)

@app.get("/api/companies/{company_id}/software-projects/{project_id}/runs/{run_id}/test-result")
def get_software_task_test_result(company_id: int, project_id: int, run_id: int, ctx: TenantContext = Depends(software_read)):
    """Return a test report for a run in the caller's company; never executes tests."""
    user, db = ctx.user, ctx.db
    row = db.query(SoftwareTaskRun).filter_by(id=run_id, company_id=company_id, project_id=project_id).first()
    if not row:
        raise HTTPException(404, "طلب التنفيذ غير موجود")
    try:
        stored_result = json.loads(row.result_json or "{}")
    except (ValueError, TypeError):
        stored_result = {}
    if isinstance(stored_result, dict) and isinstance(stored_result.get("test_result"), dict):
        return {"run_id": row.id, **stored_result["test_result"], "persisted": True}
    if not row.artifact_path:
        return {"run_id": row.id, "status": "not_available", "tests_executed": False, "message": "لم ينشئ العامل حزمة مخرجات لهذا الطلب بعد."}
    try:
        artifact = Path(row.artifact_path).resolve(strict=True)
        # Worker artifact layout is company-N/project-N/run-N; require exact numeric identity.
        if (artifact.name != f"run-{row.id}" or artifact.parent.name != f"project-{row.project_id}" or
                artifact.parent.parent.name != f"company-{row.company_id}" or not artifact.is_dir()):
            raise ValueError("artifact_identity_mismatch")
        report_path = (artifact / "test_result.json").resolve(strict=True)
        if report_path.parent != artifact or not report_path.is_file():
            raise ValueError("invalid_test_report_path")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if not isinstance(report, dict) or not isinstance(report.get("status"), str):
            raise ValueError("invalid_test_report")
    except FileNotFoundError:
        return {"run_id": row.id, "status": "not_available", "tests_executed": False, "message": "لم تُسجّل نتيجة اختبار لهذا الطلب بعد."}
    except (OSError, ValueError, json.JSONDecodeError):
        raise HTTPException(409, "تعذر التحقق من ملف نتيجة الاختبار")
    return {"run_id": row.id, **report}

@app.get("/api/companies/{company_id}/software-projects/{project_id}/runs")
def list_software_task_runs(
    company_id: int,
    project_id: int,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000000),
    ctx: TenantContext = Depends(software_read),
):
    """List run history with bounded pagination and tenant/project scoping."""
    user, db = ctx.user, ctx.db
    if not db.query(SoftwareProject.id).filter_by(id=project_id, company_id=company_id).first():
        raise HTTPException(404, "المشروع البرمجي غير موجود")
    query = db.query(SoftwareTaskRun).filter_by(company_id=company_id, project_id=project_id)
    total = query.count()
    rows = query.order_by(SoftwareTaskRun.created_at.desc(), SoftwareTaskRun.id.desc()).offset(offset).limit(limit).all()
    return {
        "items": [software_run_json(x) for x in rows],
        "pagination": {"limit": limit, "offset": offset, "total": total, "has_more": offset + len(rows) < total},
    }

@app.get("/api/companies/{company_id}/software-projects/{project_id}/quality-metrics")
def get_software_project_quality_metrics(
    company_id: int, project_id: int,
    ctx: TenantContext = Depends(software_read),
):
    """Summarize execution and test evidence for one company-scoped project."""
    user, db = ctx.user, ctx.db
    if not db.query(SoftwareProject.id).filter_by(id=project_id, company_id=company_id).first():
        raise HTTPException(404, "المشروع البرمجي غير موجود")
    runs = db.query(SoftwareTaskRun).filter_by(
        company_id=company_id, project_id=project_id
    ).order_by(SoftwareTaskRun.id.asc()).all()
    return {"company_id": company_id, "project_id": project_id, **summarize_runs(runs)}

@app.post("/api/companies/{company_id}/software-projects/{project_id}/repair-attempts", status_code=201)
def create_software_repair_attempt(company_id: int, project_id: int, body: SoftwareRepairAttemptIn, ctx: TenantContext = Depends(software_write)):
    """Persist repair evidence. Recording an outcome never approves deployment or promotion."""
    user, db = ctx.user, ctx.db
    if not db.query(SoftwareProject.id).filter_by(id=project_id, company_id=company_id).first():
        raise HTTPException(404, "المشروع البرمجي غير موجود")
    if body.estimated_cost_usd is not None and not __import__("math").isfinite(body.estimated_cost_usd):
        raise HTTPException(422, "قيمة التكلفة غير صالحة")
    # A repair record must reference a real run belonging to this exact tenant/project.
    # Parse explicitly to avoid backend-dependent integer/string comparison behavior.
    try:
        linked_run_id = int(body.run_id)
    except (TypeError, ValueError):
        raise HTTPException(422, "معرّف التشغيل غير صالح")
    linked_run = db.query(SoftwareTaskRun.id).filter_by(
        id=linked_run_id, company_id=company_id, project_id=project_id
    ).first()
    if not linked_run:
        raise HTTPException(404, "التشغيل غير موجود في هذا المشروع")
    try:
        evidence_json = json.dumps(body.evidence, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise HTTPException(422, "بيانات الأدلة غير صالحة")
    if len(evidence_json.encode("utf-8")) > 20000:
        raise HTTPException(413, "حجم بيانات الأدلة يتجاوز الحد المسموح")
    row = SoftwareRepairAttempt(company_id=company_id, project_id=project_id, run_id=str(linked_run_id), attempt=body.attempt, outcome=body.outcome, before_fingerprint=body.before_fingerprint, after_fingerprint=body.after_fingerprint, estimated_cost_usd=body.estimated_cost_usd, evidence_json=evidence_json, created_by=user.id)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "محاولة الإصلاح مسجلة مسبقًا لهذا التشغيل")
    db.refresh(row)
    return {"id": row.id, "run_id": row.run_id, "attempt": row.attempt, "outcome": row.outcome, "created_at": row.created_at.isoformat(), "human_review_required": True, "promotion_allowed": False}

@app.get("/api/companies/{company_id}/software-projects/{project_id}/repair-attempts")
def list_software_repair_attempts(company_id: int, project_id: int, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0, le=1000000), ctx: TenantContext = Depends(software_read)):
    """Paginated repair history and aggregate metrics, scoped to membership/company/project."""
    user, db = ctx.user, ctx.db
    if not db.query(SoftwareProject.id).filter_by(id=project_id, company_id=company_id).first():
        raise HTTPException(404, "المشروع البرمجي غير موجود")
    from app.software_repair_history import summarize_repair_history
    query = db.query(SoftwareRepairAttempt).filter_by(company_id=company_id, project_id=project_id)
    total = query.count()
    rows = query.order_by(SoftwareRepairAttempt.created_at.desc(), SoftwareRepairAttempt.id.desc()).offset(offset).limit(limit).all()
    all_rows = query.order_by(SoftwareRepairAttempt.id.asc()).all()
    records = [{"run_id": r.run_id, "attempt": r.attempt, "outcome": r.outcome, "before_fingerprint": r.before_fingerprint, "after_fingerprint": r.after_fingerprint, "estimated_cost_usd": r.estimated_cost_usd} for r in all_rows]
    items = [{"id": r.id, "run_id": r.run_id, "attempt": r.attempt, "outcome": r.outcome, "before_fingerprint": r.before_fingerprint, "after_fingerprint": r.after_fingerprint, "estimated_cost_usd": r.estimated_cost_usd, "created_at": r.created_at.isoformat()} for r in rows]
    return {"items": items, "pagination": {"limit": limit, "offset": offset, "total": total, "has_more": offset + len(rows) < total}, "metrics": summarize_repair_history(records)}



@app.post("/api/companies/{company_id}/software-projects/{project_id}/runs/{run_id}/repair-report", status_code=201)
def save_software_repair_cycle_report(company_id: int, project_id: int, run_id: int, body: SoftwareRepairCycleReportIn, ctx: TenantContext = Depends(software_write)):
    """Build and persist a sanitized repair-cycle report for a tenant-scoped run."""
    user, db = ctx.user, ctx.db
    run = db.query(SoftwareTaskRun).filter_by(id=run_id, company_id=company_id, project_id=project_id).first()
    if run is None:
        raise HTTPException(404, "التشغيل غير موجود في هذا المشروع")
    from app.software_repair_report import build_repair_cycle_report
    try:
        report = build_repair_cycle_report(body.cycle_result)
        encoded = json.dumps(report, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, "بيانات تقرير الإصلاح غير صالحة") from exc
    if len(encoded.encode("utf-8")) > 100000:
        raise HTTPException(413, "حجم تقرير الإصلاح يتجاوز الحد المسموح")
    row = db.query(SoftwareRepairCycleReport).filter_by(company_id=company_id, project_id=project_id, run_id=run_id).first()
    created = row is None
    if created:
        row = SoftwareRepairCycleReport(company_id=company_id, project_id=project_id, run_id=run_id, report_json=encoded, created_by=user.id)
        db.add(row)
    else:
        row.report_json = encoded
        row.created_by = user.id
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "تعذر حفظ تقرير الإصلاح بسبب تعارض متزامن")
    db.refresh(row)
    return {"id": row.id, "run_id": row.run_id, "created": created, "report": report, "human_review_required": True, "promotion_allowed": False}


@app.get("/api/companies/{company_id}/software-projects/{project_id}/runs/{run_id}/repair-report")
def get_software_repair_cycle_report(company_id: int, project_id: int, run_id: int, ctx: TenantContext = Depends(software_read)):
    """Read a saved report only when membership and run tenant/project match."""
    user, db = ctx.user, ctx.db
    run = db.query(SoftwareTaskRun.id).filter_by(id=run_id, company_id=company_id, project_id=project_id).first()
    if run is None:
        raise HTTPException(404, "التشغيل غير موجود في هذا المشروع")
    row = db.query(SoftwareRepairCycleReport).filter_by(company_id=company_id, project_id=project_id, run_id=run_id).first()
    if row is None:
        raise HTTPException(404, "تقرير الإصلاح غير موجود")
    return {"id": row.id, "run_id": row.run_id, "report": json.loads(row.report_json), "created_at": row.created_at.isoformat(), "updated_at": row.updated_at.isoformat(), "human_review_required": True, "promotion_allowed": False}


@app.get("/api/companies/{company_id}/software-projects/{project_id}/runs/{run_id}/events")
def list_software_task_run_events(
    company_id: int, project_id: int, run_id: int,
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1000000),
    ctx: TenantContext = Depends(software_read),
):
    """Return a paginated, tenant-scoped timeline for one run."""
    user, db = ctx.user, ctx.db
    run = db.query(SoftwareTaskRun.id).filter_by(id=run_id, company_id=company_id, project_id=project_id).first()
    if not run:
        raise HTTPException(404, "طلب التنفيذ غير موجود")
    query = db.query(SoftwareTaskRunEvent).filter_by(company_id=company_id, project_id=project_id, run_id=run_id)
    total = query.count()
    rows = query.order_by(SoftwareTaskRunEvent.created_at.asc(), SoftwareTaskRunEvent.id.asc()).offset(offset).limit(limit).all()
    return {"items": [{"id": e.id, "run_id": e.run_id, "event_type": e.event_type,
        "from_status": e.from_status, "to_status": e.to_status,
        "actor_user_id": e.actor_user_id, "details": json.loads(e.details_json or "{}"),
        "created_at": e.created_at.isoformat()} for e in rows],
        "pagination": {"limit": limit, "offset": offset, "total": total, "has_more": offset + len(rows) < total}}

@app.post("/api/companies/{company_id}/software-projects/{project_id}/runs/{run_id}/approve")
def approve_software_task_run(company_id: int, project_id: int, run_id: int, body: SoftwareTaskRunApproval, ctx: TenantContext = Depends(software_write)):
    user, db = ctx.user, ctx.db
    row = db.query(SoftwareTaskRun).filter_by(id=run_id, company_id=company_id, project_id=project_id).first()
    if not row:
        raise HTTPException(404, "طلب التنفيذ غير موجود")
    if row.status != "awaiting_approval":
        raise HTTPException(409, "طلب التنفيذ ليس بانتظار الموافقة")
    # Self-review rule (same as lifecycle.can_review): the requester may not approve their own run, except the owner
    # of a one-member organization.
    if row.requested_by == user.id and not (ctx.role == "owner" and db.query(Membership).filter_by(company_id=company_id).count() == 1):
        audit(db, company_id, user.id, "software_task.run_self_approval_denied", "software_task_run", row.id, {})
        db.commit()
        raise HTTPException(403, "لا يمكن لمقدّم الطلب الموافقة على طلبه")
    previous_status = row.status
    transition_run(row, "approved_waiting_for_worker")
    record_run_event(db, row, "run_approved", actor_user_id=user.id, from_status=previous_status, to_status=row.status, details={"approval_note": body.approval_note.strip()})
    row.approval_note = body.approval_note.strip()
    row.updated_at = datetime.now(timezone.utc)
    audit(db, company_id, user.id, "software_task.run_approved", "software_task_run", row.id, {"execution_mode": row.execution_mode, "worker_started": False})
    db.commit(); db.refresh(row)
    return {**software_run_json(row), "message": "تم تسجيل الموافقة. سيعالج عامل البرمجيات الطلب عند تشغيله؛ لا تُنفّذ الشيفرات الاعتباطية."}

def software_run_json(row):
    try:
        result = json.loads(row.result_json or "{}")
    except (ValueError, TypeError):
        result = {}
    return {"id": row.id, "project_id": row.project_id, "task_id": row.task_id, "request_id": row.request_id, "status": row.status, "execution_mode": row.execution_mode, "approval_note": row.approval_note, "result": result, "artifact_path": row.artifact_path, "requested_by": row.requested_by, "created_at": row.created_at.isoformat(), "updated_at": row.updated_at.isoformat()}

@app.get("/metrics", include_in_schema=False)
def prometheus_metrics(request: Request):
    """Prometheus scrape endpoint. Open by default (restrict at the network layer); when METRICS_BEARER_TOKEN is set it
    requires `Authorization: Bearer <token>` (constant-time compare, 401 otherwise)."""
    token = settings.metrics_bearer_token
    if token:
        import hmac
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied.encode("utf-8"), f"Bearer {token}".encode("utf-8")):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
    return metrics_response()


@app.get("/health")
def health():
    """Liveness probe: confirms the API process is responding."""
    return {"status": "ok", "app": settings.app_name, "version": app.version}

@app.get("/health/ready")
def readiness(db: Session = Depends(get_db)):
    """Readiness probe: confirms the API can reach its configured database."""
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        log.exception("Database readiness check failed")
        raise HTTPException(status_code=503, detail="database_unavailable")
    return {"status": "ready", "database": "ok", "version": app.version}

@app.post("/api/setup/bootstrap")
def bootstrap(body: Bootstrap, db: Session = Depends(get_db)):
    if settings.environment == "production" and (settings.bootstrap_token.startswith("unsafe-") or len(settings.bootstrap_token) < 32):
        raise HTTPException(503, "Configure a strong BOOTSTRAP_TOKEN before setup")
    if settings.bootstrap_token.startswith("unsafe-") or len(settings.bootstrap_token) < 32:
        raise HTTPException(503, "يجب ضبط BOOTSTRAP_TOKEN قوي بطول 32 حرفًا على الأقل")
    if not hmac.compare_digest(body.setup_token, settings.bootstrap_token): raise HTTPException(403, "رمز الإعداد غير صحيح")
    if db.query(func.count(Company.id)).scalar() or db.query(func.count(User.id)).scalar(): raise HTTPException(409, "تم إعداد النظام مسبقًا")
    try:
        owner = User(email=str(body.owner_email).lower(), full_name=body.owner_full_name, password_hash=hash_password(body.owner_password))
        company = Company(name=body.company_name); db.add_all([owner, company]); db.flush()
        with system_scope(db, "bootstrap"):     # first owner membership: no tenant/user context exists yet
            db.add(Membership(user_id=owner.id, company_id=company.id, role="owner")); db.flush()
        depts = {}
        for name, desc in [("الإدارة","الأهداف والحوكمة"),("التقنية والذكاء الاصطناعي","تطوير البرمجيات والأنظمة الذكية"),("المنتجات الرقمية","بناء المنتجات الرقمية"),("SaaS","تشغيل البرمجيات كخدمة"),("التسويق والمبيعات","اكتساب العملاء والإيرادات"),("العمليات","التنفيذ والجودة")]:
            d = Department(company_id=company.id, name=name, description=desc); db.add(d); depts[name]=d
        db.flush()
        for name, purpose, dept in [("Operations Planner","تحويل الأهداف إلى مهام", "الإدارة"),("Engineering Assistant","المساعدة في تحليل مهام التطوير","التقنية والذكاء الاصطناعي"),("Growth Analyst","اقتراح تجارب نمو وتسويق","التسويق والمبيعات")]:
            db.add(Agent(company_id=company.id, department_id=depts[dept].id, name=name, purpose=purpose, allowed_tools_json='["task.read","task.create","plan.generate"]'))
        audit(db, company.id, owner.id, "company.bootstrap", "company", company.id, {"company_name":company.name})
        db.commit(); return {"company_id":company.id,"owner_user_id":owner.id,"message":"تم إنشاء الشركة والأقسام والوكلاء الافتراضيين"}
    except Exception:
        db.rollback(); raise

@app.post("/api/auth/login")
def login(request: Request, form: OAuth2PasswordRequestForm = Depends(), mfa_code: str | None = Form(default=None), db: Session = Depends(get_db)):
    normalized_username = form.username.strip().lower()
    # Use the direct client address only. Configure trusted proxy handling at the ASGI server.
    ip_key = "ip:" + (request.client.host if request.client else "unknown")
    account_key = login_rate_limiter.account_key(normalized_username)
    keys = [ip_key, account_key]
    retry_after = login_rate_limiter.retry_after(keys)
    if retry_after:
        raise HTTPException(429, "محاولات دخول كثيرة. حاول مرة أخرى لاحقًا.",
                            headers={"Retry-After": str(retry_after)})

    user = db.query(User).filter(User.email == normalized_username).first()
    valid_mfa = True
    if user and user.is_active and user.mfa_enabled:
        if not mfa_code or not user.mfa_secret_encrypted:
            valid_mfa = False
        else:
            try:
                valid_mfa = verify_totp(decrypt_totp_secret(user.mfa_secret_encrypted), mfa_code)
            except MFAConfigurationError:
                log.exception("MFA verification configuration error")
                raise HTTPException(503, "خدمة التحقق متعدد العوامل غير مهيأة")
    if not user or not user.is_active or not verify_password(form.password, user.password_hash) or not valid_mfa:
        login_rate_limiter.record_failure(keys)
        log.warning("Failed login attempt", extra={"client_ip": request.client.host if request.client else None})
        # Keep the response generic to avoid account enumeration.
        raise HTTPException(401, "البريد الإلكتروني أو كلمة المرور غير صحيحة", headers={"WWW-Authenticate":"Bearer"})

    login_rate_limiter.clear([account_key])
    return _issue_session(db, request, user)

def _issue_session(db: Session, request: Request, user: User) -> dict:
    """Create the AuthSession + access token for an authenticated user (shared by password login and OIDC SSO)."""
    # Opportunistically purge expired revocation records to bound table growth.
    db.query(RevokedToken).filter(RevokedToken.expires_at < datetime.now(timezone.utc)).delete(synchronize_session=False)
    db.commit()
    access_token = make_token(user.id, user.token_version)
    token_payload = jwt.decode(access_token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    db.add(AuthSession(
        session_id=str(token_payload["jti"]),
        user_id=user.id,
        expires_at=datetime.fromtimestamp(int(token_payload["exp"]), tz=timezone.utc),
        ip_address=(request.client.host[:64] if request.client else "unknown"),
        user_agent=(request.headers.get("user-agent", "")[:512]),
    ))
    db.commit()
    return {"access_token":access_token,"token_type":"bearer","expires_in":settings.access_token_minutes*60}

def _send_password_reset_email(email: str, token: str) -> bool:
    """Send reset instructions only when SMTP is configured; never log the token."""
    if not (settings.smtp_host and settings.smtp_from_email):
        log.error("Password reset requested but SMTP is not configured")
        return False
    message = EmailMessage()
    message["Subject"] = "إعادة تعيين كلمة المرور — AI Business OS"
    message["From"] = settings.smtp_from_email
    message["To"] = email
    reset_url = settings.public_base_url.rstrip("/") + "/reset-password?token=" + token
    message.set_content(
        "تلقينا طلبًا لإعادة تعيين كلمة المرور. إذا لم تطلب ذلك فتجاهل هذه الرسالة.\n"
        "الرابط صالح لمدة 30 دقيقة ولمرة واحدة: " + reset_url + "\n"
    )
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as server:
            server.ehlo()
            if settings.smtp_use_tls:
                server.starttls()
                server.ehlo()
            if settings.smtp_username:
                server.login(settings.smtp_username, settings.smtp_password)
            server.send_message(message)
        return True
    except Exception:
        log.exception("Password reset email delivery failed")
        return False


@app.post("/api/auth/password-reset/request")
def request_password_reset(body: PasswordResetRequestIn, request: Request, db: Session = Depends(get_db)):
    """Generic response prevents account enumeration; SMTP delivery is required to complete reset."""
    email = str(body.email).strip().lower()
    ip = request.client.host if request.client else "unknown"
    keys = ["ip:" + ip, reset_rate_limiter.account_key(email)]
    retry = reset_rate_limiter.retry_after(keys)
    if retry:
        raise HTTPException(429, "طلبات كثيرة. حاول مرة أخرى لاحقًا.", headers={"Retry-After": str(retry)})
    reset_rate_limiter.record_failure(keys)
    user = db.query(User).filter(User.email == email, User.is_active.is_(True)).first()
    if user:
        # Invalidate any outstanding, unused reset tokens for this user.
        now = datetime.now(timezone.utc)
        db.query(PasswordResetToken).filter(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None)
        ).update({PasswordResetToken.used_at: now}, synchronize_session=False)
        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        db.add(PasswordResetToken(token_hash=token_hash, user_id=user.id, expires_at=now + timedelta(minutes=30)))
        db.commit()
        # If delivery fails, invalidate the token; never expose it in API responses or logs.
        if not _send_password_reset_email(user.email, raw_token):
            reset_row = db.get(PasswordResetToken, token_hash)
            if reset_row is not None and reset_row.used_at is None:
                reset_row.used_at = datetime.now(timezone.utc)
                db.commit()
    return {"ok": True, "message": "إذا كان البريد مرتبطًا بحساب نشط، فستصل تعليمات الاستعادة إلى البريد."}


@app.post("/api/auth/password-reset/confirm")
def confirm_password_reset(body: PasswordResetConfirmIn, db: Session = Depends(get_db)):
    token_hash = hashlib.sha256(body.token.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    reset = db.get(PasswordResetToken, token_hash)
    if not reset or reset.used_at is not None:
        raise HTTPException(400, "رمز الاستعادة غير صالح أو مستخدم")
    expires = reset.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires <= now:
        raise HTTPException(400, "انتهت صلاحية رمز الاستعادة")
    user = db.get(User, reset.user_id)
    if not user or not user.is_active:
        raise HTTPException(400, "تعذر استعادة كلمة المرور لهذا الحساب")
    reset.used_at = now
    user.password_hash = hash_password(body.new_password)
    user.token_version = int(user.token_version or 0) + 1
    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at.is_(None)
    ).update({PasswordResetToken.used_at: now}, synchronize_session=False)
    db.query(AuthSession).filter(
        AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None)
    ).update({AuthSession.revoked_at: now}, synchronize_session=False)
    audit_user_security_event(db, user.id, "auth.password.reset", {"sessions_invalidated": True})
    db.commit()
    return {"ok": True, "message": "تم تغيير كلمة المرور. سجّل الدخول باستخدام كلمة المرور الجديدة."}


@app.post("/api/auth/logout")
def logout(token: str = Depends(oauth), user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Revoke the presented access token; other active sessions remain valid."""
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        token_id = str(payload["jti"])
        expires_at = datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc)
    except (InvalidTokenError, KeyError, TypeError, ValueError, OverflowError):
        raise HTTPException(401, "رمز الدخول غير صالح")
    if db.get(RevokedToken, token_id) is None:
        db.add(RevokedToken(jti=token_id, user_id=user.id, expires_at=expires_at))
    session_record = db.get(AuthSession, token_id)
    if session_record is not None and session_record.revoked_at is None:
        session_record.revoked_at = datetime.now(timezone.utc)
    audit_user_security_event(db, user.id, "auth.session.logout", {"method": "bearer_token"})
    db.commit()
    return {"ok": True, "message": "تم تسجيل الخروج وإبطال رمز الجلسة الحالي"}


@app.get("/api/me")
def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    memberships = db.query(Membership, Company).join(Company, Company.id==Membership.company_id).filter(Membership.user_id==user.id).all()
    return {"id":user.id,"email":user.email,"full_name":user.full_name,"mfa_enabled":bool(user.mfa_enabled),
            "companies":[{"id":m.company_id,"name":c.name,"role":m.role,"status":m.status} for m,c in memberships]}


@app.get("/api/companies/{company_id}/iam/permissions")
def company_iam_permissions(company_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    membership = get_membership(company_id, user, db)
    decision = authorize(
        role=membership.role,
        permission="iam.read",
        membership_company_id=membership.company_id,
        requested_company_id=company_id,
    )
    if not decision.allowed:
        raise HTTPException(403, "ليست لديك الصلاحية المطلوبة")
    return {"company_id": company_id, "role": membership.role,
            "policy_version": "1.3.0", "permissions": list(effective_permissions(membership.role))}


@app.get("/api/auth/sessions")
def list_auth_sessions(user: User = Depends(current_user), db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    rows = db.query(AuthSession).filter(
        AuthSession.user_id == user.id,
        AuthSession.revoked_at.is_(None),
        AuthSession.expires_at > now,
    ).order_by(AuthSession.created_at.desc()).all()
    return {"items": [
        {"session_id": row.session_id, "created_at": row.created_at.isoformat(),
         "last_seen_at": row.last_authenticated_at.isoformat(), "expires_at": row.expires_at.isoformat(),
         "ip_address": row.ip_address, "user_agent": row.user_agent}
        for row in rows
    ]}


@app.delete("/api/auth/sessions/{session_id}")
def revoke_auth_session(session_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = db.query(AuthSession).filter_by(session_id=session_id, user_id=user.id).first()
    if row is None:
        raise HTTPException(404, "الجلسة غير موجودة")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(timezone.utc)
        if db.get(RevokedToken, row.session_id) is None:
            db.add(RevokedToken(jti=row.session_id, user_id=user.id, expires_at=row.expires_at))
        audit_user_security_event(db, user.id, "auth.session.revoked", {"scope": "single_session"})
        db.commit()
    return {"ok": True, "message": "تم إبطال الجلسة المحددة"}


@app.post("/api/auth/mfa/setup")
def setup_mfa(password: str = Form(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not verify_password(password, user.password_hash):
        raise HTTPException(403, "أعد إدخال كلمة المرور لبدء إعداد MFA")
    if user.mfa_enabled:
        raise HTTPException(409, "المصادقة متعددة العوامل مفعّلة بالفعل")
    try:
        secret = generate_totp_secret()
        user.mfa_secret_encrypted = encrypt_totp_secret(secret)
        db.commit()
        return {"secret": secret, "provisioning_uri": provisioning_uri(secret, user.email),
                "algorithm": "TOTP-SHA1", "digits": 6, "period_seconds": 30,
                "message": "احفظ السر في تطبيق مصادقة، ثم أكّد الإعداد بالرمز الحالي."}
    except MFAConfigurationError as exc:
        db.rollback()
        raise HTTPException(503, str(exc))


@app.post("/api/auth/mfa/enable")
def enable_mfa(code: str = Form(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.mfa_enabled:
        raise HTTPException(409, "المصادقة متعددة العوامل مفعّلة بالفعل")
    if not user.mfa_secret_encrypted:
        raise HTTPException(400, "ابدأ إعداد المصادقة متعددة العوامل أولًا")
    try:
        secret = decrypt_totp_secret(user.mfa_secret_encrypted)
    except MFAConfigurationError as exc:
        raise HTTPException(503, str(exc))
    if not verify_totp(secret, code):
        raise HTTPException(400, "رمز المصادقة غير صحيح")
    user.mfa_enabled = True
    audit_user_security_event(db, user.id, "auth.mfa.enabled", {"factor": "totp"})
    db.commit()
    log.info("MFA enabled", extra={"user_id": user.id})
    return {"ok": True, "mfa_enabled": True}


@app.post("/api/auth/mfa/disable")
def disable_mfa(password: str = Form(...), code: str = Form(...),
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.mfa_enabled or not user.mfa_secret_encrypted:
        raise HTTPException(409, "المصادقة متعددة العوامل غير مفعّلة")
    if not verify_password(password, user.password_hash):
        raise HTTPException(403, "تعذر التحقق من كلمة المرور")
    try:
        secret = decrypt_totp_secret(user.mfa_secret_encrypted)
    except MFAConfigurationError as exc:
        raise HTTPException(503, str(exc))
    if not verify_totp(secret, code):
        raise HTTPException(403, "رمز المصادقة غير صحيح")
    user.mfa_enabled = False
    user.mfa_secret_encrypted = None
    user.token_version = int(user.token_version or 0) + 1
    now = datetime.now(timezone.utc)
    db.query(AuthSession).filter(
        AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None)
    ).update({AuthSession.revoked_at: now}, synchronize_session=False)
    audit_user_security_event(db, user.id, "auth.mfa.disabled", {"sessions_invalidated": True})
    db.commit()
    log.info("MFA disabled and active tokens invalidated", extra={"user_id": user.id})
    return {"ok": True, "mfa_enabled": False, "sessions_invalidated": True}

@app.get("/api/companies/{company_id}/dashboard")
def dashboard(company_id: int, ctx: TenantContext = Depends(tasks_read)):
    user, db = ctx.user, ctx.db
    counts = dict(db.query(Task.status, func.count(Task.id)).filter_by(company_id=company_id).group_by(Task.status).all())
    finance_rows = db.query(FinanceEntry.currency, FinanceEntry.entry_type, func.sum(FinanceEntry.amount_minor)).filter_by(company_id=company_id).group_by(FinanceEntry.currency, FinanceEntry.entry_type).all()
    finance_summary = {}
    for currency, entry_type, amount in finance_rows:
        finance_summary.setdefault(currency, {"income_minor": 0, "expense_minor": 0})
        key = "income_minor" if entry_type == "income" else "expense_minor"
        finance_summary[currency][key] += int(amount or 0)
    return {
        "tasks_total": sum(counts.values()),
        "tasks_pending": counts.get("pending", 0),
        "tasks_approved": counts.get("approved", 0),
        "tasks_rejected": counts.get("rejected", 0),
        "tasks_in_progress": counts.get("in_progress", 0),
        "tasks_completed": counts.get("completed", 0),
        "agents_total": db.query(func.count(Agent.id)).filter_by(company_id=company_id).scalar() or 0,
        "customers_total": db.query(func.count(Customer.id)).filter_by(company_id=company_id).scalar() or 0,
        "projects_total": db.query(func.count(Project.id)).filter_by(company_id=company_id).scalar() or 0,
        "products_total": db.query(func.count(Product.id)).filter_by(company_id=company_id).scalar() or 0,
        "finance_by_currency": finance_summary,
    }

@app.post("/api/companies/{company_id}/ai-ceo/plans/preview")
def ai_ceo_plan_preview(company_id: int, body: GoalIn, ctx: TenantContext = Depends(tasks_create)):
    """Prepare a proposed work plan without writing tasks or executing business actions."""
    user, db = ctx.user, ctx.db
    tasks, source, info = make_plan_ex(body.goal, "AI CEO company operations", ["task.read", "plan.generate"],
                                       db=db, company_id=company_id, user_id=user.id)
    return {
        "goal": body.goal,
        "source": source,
        "fallback_reason": info["reason"],
        "ai_request_id": info["request_id"],
        "requires_approval": True,
        "tasks": tasks,
        "safety": {"read_only": True, "tasks_created": 0, "actions_executed": 0},
    }

@app.post("/api/companies/{company_id}/ai-ceo/plans/approve")
def ai_ceo_plan_approve(company_id: int, body: PlanApproveIn, ctx: TenantContext = Depends(tasks_approve)):
    """Create pending tasks once per client request_id; replay returns the original result."""
    user, db = ctx.user, ctx.db
    request_fingerprint = hashlib.sha256(json.dumps(
        {"goal": body.goal, "tasks": [row.model_dump() for row in body.tasks]},
        ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    prior = db.query(AICEOPlanApproval).filter_by(company_id=company_id, request_id=body.request_id).first()
    if prior:
        prior_result = json.loads(prior.result_json)
        if prior.goal != body.goal or prior.approved_by != user.id or prior_result.get("request_fingerprint") != request_fingerprint:
            raise HTTPException(409, "request_id سبق استخدامه لطلب مختلف أو بواسطة مستخدم آخر")
        return {**prior_result, "idempotent_replay": True}

    created = []
    try:
        approval = AICEOPlanApproval(company_id=company_id, request_id=body.request_id, approved_by=user.id, goal=body.goal, result_json="{}")
        db.add(approval)
        db.flush()
        for row in body.tasks:
            task = Task(company_id=company_id, title=row.title.strip(), description=row.description,
                        priority=row.priority, status="pending", created_by=user.id)
            db.add(task)
            db.flush()
            lifecycle.record_created(db, task, actor_user_id=user.id, source="legacy_ai_ceo_plan", announce=True)
            created.append(task)
        result = {"goal": body.goal, "request_id": body.request_id, "request_fingerprint": request_fingerprint,
                  "created_count": len(created), "tasks": [task_json(task) for task in created],
                  "safety": {"tasks_created": len(created), "actions_executed": 0, "status": "pending"},
                  "idempotent_replay": False}
        approval.result_json = json.dumps(result, ensure_ascii=False)
        audit(db, company_id, user.id, "ai_ceo.plan.approved", "plan", body.request_id,
              {"goal": body.goal, "task_ids": [task.id for task in created], "task_count": len(created), "request_id": body.request_id})
        db.commit()
        return result
    except Exception as exc:
        db.rollback()
        # A concurrent duplicate request may win the unique constraint. Return its committed result.
        prior = db.query(AICEOPlanApproval).filter_by(company_id=company_id, request_id=body.request_id).first()
        if prior and prior.goal == body.goal and prior.approved_by == user.id:
            prior_result = json.loads(prior.result_json)
            if prior_result.get("request_fingerprint") == request_fingerprint:
                return {**prior_result, "idempotent_replay": True}
        if isinstance(exc, HTTPException):
            raise
        raise

@app.get("/api/companies/{company_id}/ai-ceo/briefing")
def ai_ceo_briefing(company_id: int, ctx: TenantContext = Depends(tasks_read)):
    """Read-only executive briefing based on persisted business records; it does not execute actions."""
    user, db = ctx.user, ctx.db
    now = datetime.now(timezone.utc)

    task_counts = dict(db.query(Task.status, func.count(Task.id)).filter_by(company_id=company_id).group_by(Task.status).all())
    open_tasks = db.query(Task).filter_by(company_id=company_id).filter(Task.status.notin_( ["completed", "rejected"] )).all()
    overdue_tasks = []
    for task in open_tasks:
        if task.due_at:
            due = task.due_at if task.due_at.tzinfo else task.due_at.replace(tzinfo=timezone.utc)
            if due < now:
                overdue_tasks.append(task)

    customer_stages = dict(db.query(Customer.stage, func.count(Customer.id)).filter_by(company_id=company_id).group_by(Customer.stage).all())
    project_statuses = dict(db.query(Project.status, func.count(Project.id)).filter_by(company_id=company_id).group_by(Project.status).all())
    product_statuses = dict(db.query(Product.status, func.count(Product.id)).filter_by(company_id=company_id).group_by(Product.status).all())
    finance_rows = db.query(FinanceEntry.currency, FinanceEntry.entry_type, func.sum(FinanceEntry.amount_minor)).filter_by(company_id=company_id).group_by(FinanceEntry.currency, FinanceEntry.entry_type).all()
    finance_by_currency = {}
    for currency, entry_type, amount in finance_rows:
        bucket = finance_by_currency.setdefault(currency, {"income_minor": 0, "expense_minor": 0, "net_minor": 0})
        key = "income_minor" if entry_type == "income" else "expense_minor"
        bucket[key] += int(amount or 0)
    for bucket in finance_by_currency.values():
        bucket["net_minor"] = bucket["income_minor"] - bucket["expense_minor"]

    recommendations = []
    if overdue_tasks:
        recommendations.append({"priority": "high", "area": "operations", "title": "معالجة المهام المتأخرة", "evidence_count": len(overdue_tasks), "suggested_next_step": "راجع المهام المتأخرة، وأعد توزيع المسؤوليات أو حدّث المواعيد بعد موافقة المسؤول."})
    pending = int(task_counts.get("pending", 0))
    if pending:
        recommendations.append({"priority": "medium", "area": "governance", "title": "مراجعة المهام التي تنتظر الاعتماد", "evidence_count": pending, "suggested_next_step": "راجع تفاصيل المهام المعلقة واعتمد أو ارفض كل مهمة قبل التنفيذ."})
    leads = int(customer_stages.get("lead", 0))
    if leads:
        recommendations.append({"priority": "medium", "area": "sales", "title": "متابعة العملاء المحتملين", "evidence_count": leads, "suggested_next_step": "راجع العملاء في مرحلة lead وحدد متابعة أو مالكًا لكل عميل."})
    active_projects = sum(int(v) for k, v in project_statuses.items() if str(k).lower() in ("active", "in_progress", "in progress"))
    if active_projects:
        recommendations.append({"priority": "medium", "area": "projects", "title": "مراجعة تقدم المشاريع النشطة", "evidence_count": active_projects, "suggested_next_step": "تحقق من المواعيد والعوائق لكل مشروع نشط."})
    if not recommendations:
        recommendations.append({"priority": "low", "area": "management", "title": "لا توجد إشارة خطر واضحة من المؤشرات الأساسية", "evidence_count": 0, "suggested_next_step": "راجع المؤشرات دوريًا وحدّث بيانات الشركة لضمان دقة الملخص."})

    return {
        "briefing_type": "rule_based_read_only",
        "company_id": company_id,
        "as_of": now.isoformat(),
        "business_overview": {
            "tasks_total": sum(int(v) for v in task_counts.values()),
            "tasks_by_status": task_counts,
            "open_tasks": len(open_tasks),
            "overdue_tasks": len(overdue_tasks),
            "customers_total": sum(int(v) for v in customer_stages.values()),
            "customers_by_stage": customer_stages,
            "projects_total": sum(int(v) for v in project_statuses.values()),
            "projects_by_status": project_statuses,
            "products_total": sum(int(v) for v in product_statuses.values()),
            "products_by_status": product_statuses,
            "finance_by_currency": finance_by_currency,
        },
        "recommendations": recommendations,
        "safety": {"read_only": True, "actions_executed": 0, "basis": "recommendations are generated from persisted database counts and statuses; no records were created or changed"},
    }


@app.get("/api/companies/{company_id}/tasks")
def list_tasks(company_id: int, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0), status: str | None = None, search: str | None = Query(None, max_length=200), ctx: TenantContext = Depends(tasks_read)):
    """Return a paginated, tenant-scoped task list with optional server-side filters."""
    user, db = ctx.user, ctx.db
    q = db.query(Task).filter_by(company_id=company_id)
    if status and status != "all":
        if status not in ("pending","approved","rejected","in_progress","completed"):
            raise HTTPException(422,"حالة المهمة غير صحيحة")
        q=q.filter(Task.status==status)
    if search and search.strip():
        term = f"%{search.strip()}%"
        q = q.filter(or_(Task.title.ilike(term), Task.description.ilike(term)))
    total=q.count(); rows=q.order_by(Task.id.desc()).offset(offset).limit(limit).all()
    return {"items":[task_json(x) for x in rows],"total":total,"limit":limit,"offset":offset}

@app.post("/api/companies/{company_id}/tasks")
def create_task(company_id: int, body: TaskIn, ctx: TenantContext = Depends(tasks_create)):
    user, db = ctx.user, ctx.db
    if body.assigned_to and not db.query(Membership).filter_by(company_id=company_id,user_id=body.assigned_to).first(): raise HTTPException(422,"المستخدم المسند إليه ليس عضوًا في الشركة")
    task=Task(company_id=company_id,title=body.title.strip(),description=body.description,action_directive=body.action_directive,priority=body.priority,created_by=user.id,assigned_to=body.assigned_to,due_at=body.due_at)
    db.add(task); db.flush(); lifecycle.record_created(db,task,actor_user_id=user.id,source="legacy_api", announce=True); audit(db,company_id,user.id,"task.created","task",task.id,{"title":task.title})
    rules=db.query(AutomationRule).filter_by(company_id=company_id,trigger_event="task.created",is_enabled=True).all()
    admins=db.query(Membership).filter(Membership.company_id==company_id,Membership.role.in_(["owner","admin"])).all()
    for rule in rules:
        config=json.loads(rule.config_json or "{}")
        if rule.action_type=="notify_admin":
            for member in admins:
                db.add(Notification(company_id=company_id,user_id=member.user_id,title="مهمة جديدة",body=config.get("message",task.title)))
        elif rule.action_type=="create_followup_task":
            followup_title=config.get("followup_title")
            if followup_title:
                follow=Task(company_id=company_id,title=str(followup_title)[:240],description=str(config.get("followup_description", ""))[:10000],priority="medium",created_by=user.id)
                db.add(follow); db.flush(); lifecycle.record_created(db,follow,actor_user_id=user.id,source="legacy_automation_followup", announce=True); audit(db,company_id,user.id,"automation.followup_created","task",follow.id,{"rule_id":rule.id,"source_task_id":task.id})
    db.commit(); db.refresh(task); return task_json(task)

@app.patch("/api/companies/{company_id}/tasks/{task_id}")
def update_task(company_id: int, task_id: int, body: TaskPatch, ctx: TenantContext = Depends(tasks_update)):
    user, db = ctx.user, ctx.db
    task=lifecycle.load_task_for_update(db,company_id,task_id)
    if not task: raise HTTPException(404,"المهمة غير موجودة")
    changes=body.model_dump(exclude_unset=True)
    if "assigned_to" in changes and changes["assigned_to"] is not None and not db.query(Membership).filter_by(company_id=company_id,user_id=changes["assigned_to"]).first(): raise HTTPException(422,"المستخدم المسند إليه ليس عضوًا في الشركة")
    before={k:getattr(task,k) for k in changes}
    content_fields = {"title", "description", "action_directive", "priority", "assigned_to", "due_at"}
    changed_content = any(k in content_fields and getattr(task, k) != v for k, v in changes.items())
    if changed_content and task.journey_state in lifecycle.REOPENABLE:
        # Phase 1: an ordinary edit never silently returns a closed (rejected/failed/cancelled/expired) task to pending.
        raise HTTPException(409, {"code": "task_reopen_required", "message": f"Task is {task.journey_state}; reopen it explicitly (POST /api/v1/organizations/{{org}}/tasks/{{id}}/reopen) before editing"})
    for k,v in changes.items(): setattr(task,k,v)
    if changed_content and task.journey_state == lifecycle.APPROVED:
        lifecycle.transition(db, task, lifecycle.AWAITING_APPROVAL, actor_user_id=user.id, operation="content_changed", reason="content edited after approval; re-review required")
    audit(db,company_id,user.id,"task.updated","task",task.id,{"before":before,"after":changes,"status_after":task.status}); db.commit(); db.refresh(task); return task_json(task)

@app.delete("/api/companies/{company_id}/tasks/{task_id}")
def delete_task(company_id: int, task_id: int, ctx: TenantContext = Depends(tasks_manage)):
    user, db = ctx.user, ctx.db
    task=db.query(Task).filter_by(company_id=company_id,id=task_id).first()
    if not task: raise HTTPException(404,"المهمة غير موجودة")
    # Phase 1: every task owns an append-only journey (task_events); a task with history is never hard-deleted. Close it
    # with POST /api/v1/organizations/{org}/tasks/{id}/cancel instead. (No frontend caller of this route exists.)
    raise HTTPException(409, {"code": "task_has_history", "message": "Tasks are never deleted: they own an immutable journey history. Cancel the task instead."})

def review_task(company_id, task_id, target, ctx: TenantContext):
    user, db = ctx.user, ctx.db
    task=lifecycle.load_task_for_update(db,company_id,task_id)
    if not task: raise HTTPException(404,"المهمة غير موجودة")
    if not lifecycle.can_review(db, ctx, task):
        raise HTTPException(403,lifecycle.SELF_REVIEW_DETAIL)
    if task.status!="pending": raise HTTPException(409,"لا يمكن مراجعة إلا المهام المنتظرة")
    lifecycle.transition(db, task, lifecycle.APPROVED if target=="approved" else lifecycle.REJECTED, actor_user_id=user.id, operation=target)
    audit(db,company_id,user.id,f"task.{target}","task",task.id); db.commit(); db.refresh(task); return task_json(task)
@app.post("/api/companies/{company_id}/tasks/{task_id}/approve")
def approve(company_id: int, task_id: int, ctx: TenantContext = Depends(tasks_approve)): return review_task(company_id,task_id,"approved",ctx)
@app.post("/api/companies/{company_id}/tasks/{task_id}/reject")
def reject(company_id: int, task_id: int, ctx: TenantContext = Depends(tasks_approve)): return review_task(company_id,task_id,"rejected",ctx)

def _status_transitions() -> dict[str, list[str]]:
    """The legacy five-status view, DERIVED from the single journey transition table (app/task_lifecycle.py)."""
    out: dict[str, set[str]] = {status: set() for status in ["pending", "approved", "in_progress", "completed", "rejected"]}
    for state, targets in lifecycle.TRANSITIONS.items():
        for target in targets:
            if lifecycle.derive_status(state) != lifecycle.derive_status(target):
                out[lifecycle.derive_status(state)].add(lifecycle.derive_status(target))
    order = ["pending", "approved", "in_progress", "completed", "rejected"]
    return {status: [t for t in order if t in out[status]] for status in order}

# Lightweight task workflow: approval -> execution -> completion.
@app.get("/api/companies/{company_id}/workflow/overview")
def workflow_overview(company_id: int, ctx: TenantContext = Depends(tasks_read)):
    user, db = ctx.user, ctx.db
    counts = dict(db.query(Task.status, func.count(Task.id)).filter_by(company_id=company_id).group_by(Task.status).all())
    now = datetime.now(timezone.utc)
    overdue = []
    for task in db.query(Task).filter_by(company_id=company_id).filter(Task.due_at.is_not(None)).filter(Task.status.notin_(["completed", "rejected"])).all():
        due = task.due_at
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        if due < now:
            overdue.append(task_json(task))
    return {
        "workflow": "task_lifecycle",
        "states": ["pending", "approved", "in_progress", "completed", "rejected"],
        "overdue_count": len(overdue),
        "transitions": _status_transitions(),
        "journey_transitions": {state: sorted(targets) for state, targets in lifecycle.TRANSITIONS.items()},
        "governed_operations": {"reopen": {"from": sorted(lifecycle.REOPENABLE), "to": lifecycle.CREATED, "permission": "tasks.manage"}},
        "counts": {state: counts.get(state, 0) for state in ["pending", "approved", "in_progress", "completed", "rejected"]},
        "note": "This is a task lifecycle workflow, not yet a general-purpose workflow designer or background scheduler."
    }

@app.get("/api/companies/{company_id}/workflow/overdue")
def workflow_overdue(company_id: int, ctx: TenantContext = Depends(tasks_read)):
    """Return overdue, nonterminal tasks. This endpoint reports overdue work; it does not run a scheduler."""
    user, db = ctx.user, ctx.db
    now = datetime.now(timezone.utc)
    rows = db.query(Task).filter_by(company_id=company_id).filter(Task.due_at.is_not(None)).filter(Task.status.notin_(["completed", "rejected"])).order_by(Task.due_at.asc()).all()
    result = []
    for task in rows:
        due = task.due_at
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        if due < now:
            result.append(task_json(task))
    return {"items": result, "count": len(result), "as_of": now.isoformat(), "note": "Computed on request; no background scheduler or automatic notification is active."}

def transition_task(company_id: int, task_id: int, target: str, ctx: TenantContext):
    user, db = ctx.user, ctx.db
    task = lifecycle.load_task_for_update(db, company_id, task_id)
    if not task:
        raise HTTPException(404, "المهمة غير موجودة")
    allowed = {"approved": "in_progress", "in_progress": "completed"}
    expected = next((source for source, dest in allowed.items() if dest == target), None)
    if not expected or task.status != expected:
        raise HTTPException(409, f"انتقال سير العمل غير صالح: {task.status} -> {target}")
    # Operators can only advance tasks assigned to them (or tasks they created when unassigned).
    if ctx.role == "operator" and task.assigned_to not in (None, user.id) and task.created_by != user.id:
        raise HTTPException(403, "لا يمكنك تنفيذ مهمة مسندة إلى عضو آخر")
    if ctx.role == "operator" and task.assigned_to not in (None, user.id):
        raise HTTPException(403, "المهمة مسندة إلى عضو آخر")
    lifecycle.transition(db, task, lifecycle.EXECUTING if target == "in_progress" else lifecycle.COMPLETED,
                         actor_user_id=user.id, operation="started" if target == "in_progress" else "completed")
    audit(db, company_id, user.id, f"task.workflow.{target}", "task", task.id, {"from": expected, "to": target})
    db.commit(); db.refresh(task)
    return task_json(task)

@app.post("/api/companies/{company_id}/tasks/{task_id}/start")
def start_task(company_id: int, task_id: int, ctx: TenantContext = Depends(tasks_update)):
    return transition_task(company_id, task_id, "in_progress", ctx)

@app.post("/api/companies/{company_id}/tasks/{task_id}/complete")
def complete_task(company_id: int, task_id: int, ctx: TenantContext = Depends(tasks_update)):
    return transition_task(company_id, task_id, "completed", ctx)

@app.get("/api/companies/{company_id}/audit")
def audit_logs(company_id: int, limit: int = Query(50,ge=1,le=100), offset: int = Query(0,ge=0), user: User = Depends(current_user), db: Session = Depends(get_db)):
    require_company(company_id,("owner","admin","manager"),user,db)
    set_rls_org(db, company_id)     # audit_logs is FORCE-RLS (0043): read under this company's scope only
    q=db.query(AuditLog).filter_by(company_id=company_id); total=q.count(); rows=q.order_by(AuditLog.id.desc()).offset(offset).limit(limit).all()
    return {"items":[{"id":x.id,"actor_user_id":x.actor_user_id,"action":x.action,"entity_type":x.entity_type,"entity_id":x.entity_id,"details":json.loads(x.details or "{}"),"created_at":x.created_at.isoformat() if x.created_at else None} for x in rows],"total":total,"limit":limit,"offset":offset}

@app.get("/api/companies/{company_id}/departments")
def list_departments(company_id:int,user:User=Depends(current_user),db:Session=Depends(get_db)):
    require_company(company_id,ROLES,user,db)
    return [{"id":x.id,"name":x.name,"description":x.description,"is_active":x.is_active} for x in db.query(Department).filter_by(company_id=company_id).order_by(Department.id).all()]
@app.post("/api/companies/{company_id}/departments")
def create_department(company_id:int,body:DepartmentIn,user:User=Depends(current_user),db:Session=Depends(get_db)):
    require_company(company_id,("owner","admin"),user,db); x=Department(company_id=company_id,name=body.name,description=body.description); db.add(x); db.flush(); audit(db,company_id,user.id,"department.created","department",x.id); db.commit(); db.refresh(x); return {"id":x.id,"name":x.name,"description":x.description,"is_active":x.is_active}

@app.get("/api/companies/{company_id}/agents")
def list_agents(company_id:int,user:User=Depends(current_user),db:Session=Depends(get_db)):
    require_company(company_id,ROLES,user,db); rows=db.query(Agent).filter_by(company_id=company_id).order_by(Agent.id).all()
    return [{"id":x.id,"name":x.name,"purpose":x.purpose,"department_id":x.department_id,"allowed_tools":json.loads(x.allowed_tools_json or "[]"),"is_enabled":x.is_enabled} for x in rows]
@app.post("/api/companies/{company_id}/agents")
def create_agent(company_id:int,body:AgentIn,user:User=Depends(current_user),db:Session=Depends(get_db)):
    require_company(company_id,("owner","admin"),user,db)
    if body.department_id and not db.query(Department).filter_by(id=body.department_id,company_id=company_id).first(): raise HTTPException(422,"القسم غير موجود في هذه الشركة")
    x=Agent(company_id=company_id,name=body.name,purpose=body.purpose,department_id=body.department_id,allowed_tools_json=json.dumps(body.allowed_tools),is_enabled=True); db.add(x); db.flush(); audit(db,company_id,user.id,"agent.created","agent",x.id,{"tools":body.allowed_tools}); db.commit(); db.refresh(x); return {"id":x.id,"name":x.name,"purpose":x.purpose,"department_id":x.department_id,"allowed_tools":body.allowed_tools,"is_enabled":x.is_enabled}
@app.post("/api/companies/{company_id}/ai-ceo/agents/assign-tasks")
def ai_ceo_assign_tasks(company_id: int, body: AgentTaskAssignmentIn, ctx: TenantContext = Depends(tasks_update)):
    """Assign existing pending tasks to an enabled company agent; assignment is not execution."""
    user, db = ctx.user, ctx.db
    if len(body.task_ids) != len(set(body.task_ids)):
        raise HTTPException(422, "لا يجوز تكرار معرف المهمة في الطلب")
    agent = db.query(Agent).filter_by(id=body.agent_id, company_id=company_id, is_enabled=True).first()
    if not agent:
        raise HTTPException(404, "الوكيل غير موجود في هذه الشركة أو أنه معطّل")
    try:
        allowed_tools = json.loads(agent.allowed_tools_json or "[]")
    except (TypeError, json.JSONDecodeError):
        raise HTTPException(500, "إعداد أدوات الوكيل غير صالح")
    if not isinstance(allowed_tools, list) or "task.read" not in allowed_tools:
        raise HTTPException(403, "الوكيل لا يملك صلاحية قراءة المهام")

    tasks = db.query(Task).filter(Task.company_id == company_id, Task.id.in_(body.task_ids)).all()
    by_id = {task.id: task for task in tasks}
    missing = [task_id for task_id in body.task_ids if task_id not in by_id]
    if missing:
        raise HTTPException(404, {"message": "بعض المهام غير موجودة في هذه الشركة", "task_ids": missing})
    invalid = [{"task_id": task.id, "status": task.status} for task in tasks if task.status not in ("pending", "approved")]
    if invalid:
        raise HTTPException(409, {"message": "يمكن إسناد المهام المعلقة أو المعتمدة فقط؛ لم تُغيّر أي مهمة", "tasks": invalid})

    changed = []
    for task_id in body.task_ids:
        task = by_id[task_id]
        previous_agent_id = task.assigned_agent_id
        task.assigned_agent_id = agent.id
        changed.append({"task_id": task.id, "previous_agent_id": previous_agent_id, "assigned_agent_id": agent.id, "status": task.status})
    audit(db, company_id, user.id, "ai_ceo.tasks.assigned_to_agent", "agent", agent.id,
          {"agent_id": agent.id, "task_ids": body.task_ids, "assignments": changed, "execution_started": False})
    db.commit()
    return {"agent_id": agent.id, "agent_name": agent.name, "assigned_count": len(changed), "assignments": changed,
            "execution_started": False, "message": "تم إسناد المهام؛ الإسناد لا يعني بدء التنفيذ"}


@app.get("/api/companies/{company_id}/ai-ceo/agents/task-queue")
def ai_ceo_agent_task_queue(
    company_id: int,
    agent_id: int | None = Query(default=None, gt=0),
    status: str | None = Query(default=None, pattern=r"^(pending|approved|in_progress|completed|rejected)$"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    ctx: TenantContext = Depends(tasks_read),
):
    """Observe agent-assigned work. Listing tasks never starts or completes execution."""
    user, db = ctx.user, ctx.db
    if agent_id is not None:
        agent = db.query(Agent).filter_by(company_id=company_id, id=agent_id).first()
        if not agent:
            raise HTTPException(404, "الوكيل غير موجود في هذه الشركة")
    query = db.query(Task).filter(Task.company_id == company_id, Task.assigned_agent_id.is_not(None))
    if agent_id is not None:
        query = query.filter(Task.assigned_agent_id == agent_id)
    if status is not None:
        query = query.filter(Task.status == status)
    total = query.count()
    rows = query.order_by(Task.updated_at.desc(), Task.id.desc()).offset(offset).limit(limit).all()
    counts_query = db.query(Task.status, func.count(Task.id)).filter(
        Task.company_id == company_id, Task.assigned_agent_id.is_not(None)
    )
    if agent_id is not None:
        counts_query = counts_query.filter(Task.assigned_agent_id == agent_id)
    counts = {state: count for state, count in counts_query.group_by(Task.status).all()}
    return {
        "items": [task_json(task) for task in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        "counts": {state: counts.get(state, 0) for state in ["pending", "approved", "in_progress", "completed", "rejected"]},
        "agent_id": agent_id,
        "execution_started": False,
        "note": "هذا المسار للمراقبة فقط؛ إسناد المهمة أو عرضها لا يشغّل الوكيل ولا يثبت إنجاز العمل.",
    }


class AgentTaskExecuteIn(BaseModel):
    request_id: str = Field(min_length=8, max_length=100)
    task_ids: list[int] = Field(min_length=1, max_length=20)

    @field_validator("task_ids")
    @classmethod
    def task_ids_must_be_unique(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("task_ids must not contain duplicates")
        return value


@app.post("/api/companies/{company_id}/ai-ceo/agents/{agent_id}/execute-assigned-tasks")
def ai_ceo_execute_assigned_tasks(
    company_id: int,
    agent_id: int,
    body: AgentTaskExecuteIn,
    ctx: TenantContext = Depends(tasks_update),
    kernel: AgentKernel = Depends(get_agent_kernel),
):
    """Execute only explicitly-authored, allowlisted internal actions for tasks assigned to this agent."""
    user, db = ctx.user, ctx.db
    canonical_task_ids = sorted(body.task_ids)
    fingerprint = hashlib.sha256(json.dumps({"agent_id": agent_id, "task_ids": canonical_task_ids}, separators=(",", ":")).encode("utf-8")).hexdigest()
    prior = db.query(AgentExecution).filter_by(company_id=company_id, request_id=body.request_id).first()
    if prior:
        if prior.request_fingerprint != fingerprint:
            raise HTTPException(409, "request_id استُخدم سابقًا لطلب مختلف")
        if prior.status == "running":
            raise HTTPException(409, {"message": "طلب التنفيذ نفسه قيد التشغيل بالفعل", "execution_id": prior.id})
        try:
            prior_result = json.loads(prior.result_json or "{}")
        except (TypeError, json.JSONDecodeError):
            prior_result = {}
        return {"execution_id": prior.id, "agent_id": prior.agent_id, "status": prior.status,
                "result": prior_result, "idempotent_replay": True,
                "message": "أُعيدت نتيجة الطلب السابق؛ لم تُشغّل الإجراءات مرة أخرى."}
    refuse_legacy_run_if_killed(db, kernel, company_id, user.id, agent_id, "ai-ceo/execute-assigned-tasks")
    agent = db.query(Agent).filter_by(id=agent_id, company_id=company_id, is_enabled=True).first()
    if not agent:
        raise HTTPException(404, "الوكيل غير موجود في هذه الشركة أو أنه معطّل")
    try:
        allowed_tools = json.loads(agent.allowed_tools_json or "[]")
    except (TypeError, json.JSONDecodeError):
        raise HTTPException(500, "إعداد أدوات الوكيل غير صالح")
    if not isinstance(allowed_tools, list) or "task.execute_internal" not in allowed_tools:
        raise HTTPException(403, "يجب منح الوكيل صلاحية task.execute_internal صراحةً قبل التنفيذ")

    tasks = db.query(Task).filter(
        Task.company_id == company_id, Task.id.in_(body.task_ids)
    ).all()
    by_id = {task.id: task for task in tasks}
    missing = [task_id for task_id in body.task_ids if task_id not in by_id]
    if missing:
        raise HTTPException(404, {"message": "بعض المهام غير موجودة في هذه الشركة", "task_ids": missing})
    unassigned = [task_id for task_id in body.task_ids if by_id[task_id].assigned_agent_id != agent_id]
    if unassigned:
        raise HTTPException(409, {"message": "يمكن للوكيل تنفيذ المهام المسندة إليه فقط", "task_ids": unassigned})
    invalid = [{"task_id": task_id, "status": by_id[task_id].status} for task_id in body.task_ids
               if by_id[task_id].status not in ("approved", "in_progress")]
    if invalid:
        raise HTTPException(409, {"message": "اعتمد المهام قبل التنفيذ؛ لم يبدأ أي إجراء", "tasks": invalid})

    execution = AgentExecution(
        company_id=company_id, agent_id=agent_id, requested_by=user.id,
        goal=f"تنفيذ الإجراءات الداخلية للمهام: {','.join(str(x) for x in body.task_ids)}",
        request_id=body.request_id, request_fingerprint=fingerprint,
        status="running", result_json=json.dumps({"task_ids": body.task_ids}, ensure_ascii=False),
    )
    db.add(execution)
    db.flush()
    audit(db, company_id, user.id, "ai_ceo.agent_task_execution_started", "agent_execution", execution.id,
          {"agent_id": agent_id, "task_ids": body.task_ids, "tool": "task.execute_internal"})
    try:
        db.commit()
    except IntegrityError:
        # A concurrent request may have committed the same idempotency key after our lookup.
        db.rollback()
        prior = db.query(AgentExecution).filter_by(company_id=company_id, request_id=body.request_id).first()
        if prior and prior.request_fingerprint == fingerprint:
            if prior.status == "running":
                raise HTTPException(409, {"message": "طلب التنفيذ نفسه قيد التشغيل بالفعل", "execution_id": prior.id})
            try:
                prior_result = json.loads(prior.result_json or "{}")
            except (TypeError, json.JSONDecodeError):
                prior_result = {}
            return {"execution_id": prior.id, "agent_id": prior.agent_id, "status": prior.status,
                    "result": prior_result, "idempotent_replay": True,
                    "message": "أُعيدت نتيجة الطلب السابق؛ لم تُشغّل الإجراءات مرة أخرى."}
        raise HTTPException(409, "تعذر حجز request_id؛ أعد المحاولة بمعرّف جديد بعد التحقق من سجل التنفيذ")
    try:
        result = run_internal_actions(company_id, InternalActionRunIn(task_ids=body.task_ids), ctx)
        failed = int(result.get("failed", 0))
        execution.status = "completed" if failed == 0 else "failed"
        execution.result_json = json.dumps(result, ensure_ascii=False, default=str)
        execution.error_message = "" if failed == 0 else f"{failed} مهمة/مهام لم تنفذ بنجاح"
        execution.finished_at = datetime.now(timezone.utc)
        audit(db, company_id, user.id, "ai_ceo.agent_task_execution_finished", "agent_execution", execution.id,
              {"agent_id": agent_id, "task_ids": body.task_ids, "status": execution.status,
               "succeeded": result.get("succeeded", 0), "failed": failed})
        db.commit()
        return {"execution_id": execution.id, "agent_id": agent_id, "status": execution.status, "result": result,
                "idempotent_replay": False,
                "message": "تم تشغيل الإجراءات الداخلية المصرح بها فقط؛ راجع النتائج ولا تعتبر المهام مكتملة تلقائيًا."}
    except Exception as exc:
        db.rollback()
        failed_execution = db.query(AgentExecution).filter_by(id=execution.id, company_id=company_id).first()
        if failed_execution:
            failed_execution.status = "failed"
            failed_execution.error_message = "تعذر إكمال طلب التنفيذ؛ راجع سجل التدقيق."
            failed_execution.finished_at = datetime.now(timezone.utc)
            audit(db, company_id, user.id, "ai_ceo.agent_task_execution_failed", "agent_execution", execution.id,
                  {"error_type": type(exc).__name__, "task_ids": body.task_ids})
            db.commit()
        log.exception("Agent assigned-task execution failed for execution_id=%s", execution.id)
        raise HTTPException(500, "تعذر إكمال تنفيذ مهام الوكيل؛ راجع سجل التنفيذ.")


@app.get("/api/companies/{company_id}/ai-ceo/agents/executions")
def ai_ceo_agent_execution_history(
    company_id: int,
    agent_id: int | None = Query(default=None, gt=0),
    status: str | None = Query(default=None, pattern=r"^(queued|running|completed|failed|cancelled)$"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    ctx: TenantContext = Depends(tasks_update),
):
    """Return company-scoped agent run history without exposing other companies' records."""
    user, db = ctx.user, ctx.db
    if agent_id is not None and not db.query(Agent.id).filter_by(company_id=company_id, id=agent_id).first():
        raise HTTPException(404, "الوكيل غير موجود في هذه الشركة")
    query = db.query(AgentExecution).filter(AgentExecution.company_id == company_id)
    if agent_id is not None:
        query = query.filter(AgentExecution.agent_id == agent_id)
    if status is not None:
        query = query.filter(AgentExecution.status == status)
    total = query.count()
    rows = query.order_by(AgentExecution.id.desc()).offset(offset).limit(limit).all()
    return {
        "items": [{
            "id": row.id,
            "agent_id": row.agent_id,
            "requested_by": row.requested_by,
            "goal": row.goal,
            "status": row.status,
            "result": json.loads(row.result_json or "{}"),
            "error_message": row.error_message,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        } for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@app.post("/api/companies/{company_id}/agents/{agent_id}/run", deprecated=True)
def run_agent(company_id:int,agent_id:int,body:AgentRunIn,ctx: TenantContext = Depends(tasks_update),
              kernel: AgentKernel = Depends(get_agent_kernel)):
    user, db = ctx.user, ctx.db
    record_legacy_agent_run_call(company_id, user.id, agent_id)   # deprecation: WARNING log + bounded counter
    # Migration backlog: this endpoint runs agents outside the governed aurora kernel (use /api/v1/.../agent-executions).
    legacy_on = settings.allow_legacy_agent_run if settings.allow_legacy_agent_run is not None else settings.environment.strip().lower() not in {"production","prod"}
    if not legacy_on:
        audit(db,company_id,user.id,"agent.legacy_run_denied","agent",agent_id,{}); db.commit()
        raise HTTPException(403,"Legacy ungoverned agent execution is disabled; use the governed /api/v1 agent-executions API")
    refuse_legacy_run_if_killed(db, kernel, company_id, user.id, agent_id, "agents/run")
    audit(db,company_id,user.id,"agent.legacy_run_attempt","agent",agent_id,{"governed":False}); db.commit()
    agent=db.query(Agent).filter_by(company_id=company_id,id=agent_id,is_enabled=True).first()
    if not agent: raise HTTPException(404,"الوكيل غير موجود أو معطّل")
    try: allowed=json.loads(agent.allowed_tools_json or "[]")
    except json.JSONDecodeError: raise HTTPException(500,"إعداد أدوات الوكيل غير صالح")
    if "plan.generate" not in allowed or "task.create" not in allowed: raise HTTPException(403,"الوكيل لا يملك صلاحية التخطيط وإنشاء المهام")
    # The plan is made BEFORE this request writes anything: the gateway records its evidence in its own transactions
    # (a pending write here would make those wait for this request). make_plan never raises: it falls back locally.
    tasks,source=make_plan(body.goal, agent.purpose, allowed, db=db, company_id=company_id, user_id=user.id)
    execution=AgentExecution(company_id=company_id,agent_id=agent.id,requested_by=user.id,goal=body.goal,status="running")
    db.add(execution); db.flush()
    try:
        created=[]
        for item in tasks:
            task=Task(company_id=company_id,title=item["title"],description=item["description"],priority=item["priority"],created_by=user.id)
            db.add(task); db.flush(); lifecycle.record_created(db,task,actor_user_id=user.id,source="legacy_agent_run", announce=True); created.append(task_json(task))
        execution.status="completed"; execution.result_json=json.dumps({"source":source,"created_tasks":created},ensure_ascii=False)
        execution.finished_at=datetime.now().astimezone()
        audit(db,company_id,user.id,"agent.run","agent",agent.id,{"goal":body.goal,"source":source,"created_tasks":len(created),"execution_id":execution.id})
        db.commit(); return {"execution_id":execution.id,"agent_id":agent.id,"agent":agent.name,"status":execution.status,"source":source,"created_tasks":created}
    except Exception as exc:
        db.rollback()
        failed=AgentExecution(company_id=company_id,agent_id=agent.id,requested_by=user.id,goal=body.goal,status="failed",error_message=f"{type(exc).__name__} (details in server logs)",finished_at=datetime.now().astimezone())
        db.add(failed); db.flush(); audit(db,company_id,user.id,"agent.run_failed","agent",agent.id,{"execution_id":failed.id,"error_type":type(exc).__name__}); db.commit()
        log.exception("Agent execution failed")
        raise HTTPException(502,"تعذر تنفيذ الوكيل. تم تسجيل الفشل؛ تحقق من إعدادات التخطيط والسجلات.")

# Increment 10c lock order for every member-mutating route: company row -> membership row(s) (ascending id) -> users row.
MEMBER_CONFLICT = "المستخدم عضو بالفعل"
OWNER_CONFLICT = "تعذر إتمام العملية بسبب تعارض متزامن؛ يجب أن يكون للشركة مالك واحد فقط. أعد المحاولة"
def _lock_company(db: Session, company_id: int):
    return db.query(Company).filter(Company.id == company_id).populate_existing().with_for_update().first()
def _lock_memberships(db: Session, company_id: int, user_ids):
    """FOR UPDATE + refresh from the DB (never trust the identity map after waiting for a lock); no-op lock on SQLite."""
    rows = (db.query(Membership).filter(Membership.company_id == company_id, Membership.user_id.in_(list(user_ids)))
            .order_by(Membership.id).populate_existing().with_for_update().all())
    return {m.user_id: m for m in rows}

@app.post("/api/companies/{company_id}/members")
def add_member(company_id:int,body:MemberIn,ctx:TenantContext=Depends(members_manage)):
    user, db = ctx.user, ctx.db
    # Only the owner may grant admin privileges; an admin cannot create peers
    # with equivalent administrative power.
    if body.role == "admin":
        ctx.require_audited("members.manage_admin","منح صلاحية admin متاح لمالك الشركة فقط")
    email=str(body.email).lower(); target=db.query(User).filter_by(email=email).first()
    if target and db.query(Membership).filter_by(company_id=company_id,user_id=target.id).first(): raise HTTPException(409,MEMBER_CONFLICT)
    pw_hash = hash_password(body.password) if target is None else None
    try:
        with db.begin_nested():   # savepoint: a concurrent duplicate (same e-mail / same membership) must be 409, never 500
            if target is None:
                target=User(email=email,full_name=body.full_name,password_hash=pw_hash); db.add(target); db.flush()
            db.add(Membership(user_id=target.id,company_id=company_id,role=body.role)); db.flush()
    except IntegrityError:
        db.rollback(); raise HTTPException(409,MEMBER_CONFLICT)
    audit(db,company_id,user.id,"member.added","user",target.id,{"role":body.role}); db.commit()
    return {"user_id":target.id,"email":target.email,"role":body.role,"message":"تمت إضافة العضو. سلّمه بيانات الدخول عبر قناة آمنة."}
@app.get("/api/companies/{company_id}/members")
def list_members(company_id:int,ctx:TenantContext=Depends(members_read)):
    db=ctx.db
    rows=db.query(Membership,User).join(User,User.id==Membership.user_id).filter(Membership.company_id==company_id).all()
    # 10d: `is_active` = account active AND membership not suspended in THIS company; `status` is the per-company state.
    return [{"user_id":u.id,"email":u.email,"full_name":u.full_name,"role":m.role,"is_active":bool(u.is_active) and m.status=="active","status":m.status} for m,u in rows]
@app.patch("/api/companies/{company_id}/members/{user_id}")
def change_role(company_id:int,user_id:int,body:RolePatch,ctx:TenantContext=Depends(members_manage)):
    user, db = ctx.user, ctx.db
    if user.id==user_id: raise HTTPException(403,"لا يمكنك تغيير دور حسابك بنفسك")
    _lock_company(db, company_id)
    m=_lock_memberships(db, company_id, [user_id]).get(user_id)
    if not m: raise HTTPException(404,"العضو غير موجود")
    if m.role == "owner": raise HTTPException(403,"لا يمكن تغيير دور المالك من خلال تعديل الأدوار؛ استخدم نقل ملكية محميًا")
    # Admins may manage operational roles, but only the owner may grant or
    # alter admin privileges. This prevents privilege escalation via role patch.
    if m.role == "admin" or body.role == "admin":
        ctx.require_audited("members.manage_admin","تعديل صلاحيات admin متاح لمالك الشركة فقط",{"target_user_id":user_id})
    m.role=body.role; audit(db,company_id,user.id,"member.role_changed","user",user_id,{"role":body.role})
    try: db.commit()
    except IntegrityError: db.rollback(); raise HTTPException(409,OWNER_CONFLICT)
    return {"user_id":user_id,"role":m.role}

@app.post("/api/companies/{company_id}/ownership/transfer")
def transfer_company_ownership(company_id: int, body: OwnershipTransferIn,
                              ctx: TenantContext = Depends(ownership_transfer)):
    """Transfer ownership only after explicit company-name confirmation."""
    user, db = ctx.user, ctx.db
    # 10c: take the company lock FIRST, then re-read (refresh) actor + target memberships under FOR UPDATE; the role
    # check below therefore sees the committed state, not the stale row the tenant dependency loaded before the lock.
    company = _lock_company(db, company_id)
    locked = _lock_memberships(db, company_id, [user.id, body.target_user_id])
    current_membership = locked.get(user.id) or get_membership(company_id, user, db)
    if company is None:
        raise HTTPException(404, "الشركة غير موجودة")
    if body.confirm_company_name.strip() != company.name:
        raise HTTPException(400, "اسم الشركة غير مطابق؛ لم يتم نقل الملكية")
    if body.target_user_id == user.id:
        raise HTTPException(400, "اختر عضوًا آخر لنقل الملكية إليه")
    # lock BOTH users in ascending id order (actor + target): opposite-direction transfers across companies would
    # otherwise take the two user rows in opposite orders and deadlock at the token_version UPDATE
    users = {u.id: u for u in db.query(User).filter(User.id.in_([user.id, body.target_user_id]))
             .order_by(User.id).populate_existing().with_for_update().all()}
    target = users.get(body.target_user_id)
    if target is None or not target.is_active:
        raise HTTPException(404, "المستخدم المستهدف غير موجود أو غير نشط")
    target_membership = locked.get(target.id)
    if target_membership is None:
        raise HTTPException(400, "يجب أن يكون المستخدم عضوًا في الشركة قبل نقل الملكية")
    if target_membership.status != "active":   # 10d: a suspended member cannot receive ownership (reactivate first)
        raise HTTPException(404, "المستخدم المستهدف غير موجود أو غير نشط")
    if current_membership.role != "owner":
        raise HTTPException(403, "نقل الملكية متاح للمالك الحالي فقط")
    previous_role = current_membership.role
    current_membership.role = "admin"
    db.flush()   # demote first: the one-owner unique index must never see two owners inside the transaction
    target_membership.role = "owner"
    # Invalidate all existing sessions of both parties after a sensitive role change.
    user.token_version = int(user.token_version or 0) + 1
    target.token_version = int(target.token_version or 0) + 1
    audit(db, company_id, user.id, "company.ownership_transferred", "company", company_id,
          {"previous_owner_user_id": user.id, "new_owner_user_id": target.id,
           "previous_owner_role": previous_role, "new_previous_owner_role": "admin"})
    try:
        db.commit()
    except IntegrityError:
        db.rollback(); raise HTTPException(409, OWNER_CONFLICT)
    return {"company_id": company_id, "previous_owner_user_id": user.id,
            "previous_owner_role": "admin", "new_owner_user_id": target.id,
            "new_owner_role": "owner",
            "message": "تم نقل الملكية. سيحتاج الطرفان إلى تسجيل الدخول مجددًا."}


@app.patch("/api/companies/{company_id}/members/{user_id}/status")
def change_member_status(company_id: int, user_id: int, body: MemberStatusPatch,
                         ctx: TenantContext = Depends(members_suspend)):
    """Suspend/reactivate a member inside THIS company only (increment 10d); only the company owner may do this.

    Per-organization: `memberships.status` flips; `users.is_active`, `token_version`, sessions and the user's other
    companies are untouched. Authorization reads the membership live (resolve_tenant / get_membership), so the
    suspension is effective on the member's next request in this company.
    """
    user, db = ctx.user, ctx.db
    if user.id == user_id:
        raise HTTPException(403, "لا يمكنك تعطيل حسابك بنفسك")
    _lock_company(db, company_id)
    membership = _lock_memberships(db, company_id, [user_id]).get(user_id)
    if not membership:
        raise HTTPException(404, "العضو غير موجود في هذه الشركة")
    if membership.role == "owner":
        raise HTTPException(403, "لا يمكن تعطيل مالك الشركة من خلال إدارة الأعضاء")
    new_status = "active" if body.is_active else "suspended"
    if membership.status != new_status:
        previous = membership.status
        membership.status = new_status
        details = {"previous_status": previous, "status": new_status, "target_role": membership.role}
        audit(db, company_id, user.id, "member.status_changed", "user", user_id, {"is_active": body.is_active, **details})
        append_audit_event(db, company_id, user.id, "member.reactivated" if body.is_active else "member.suspended",
                           "user", user_id, details)
        db.commit()
    return {"user_id": user_id, "is_active": membership.status == "active", "status": membership.status,
            "message": "تم تحديث حالة العضو في هذه الشركة فقط"}


# --- Increment 10e: invitations (replace consent-less attach). Token = 256-bit random, only its SHA-256 is stored. ---
INVITATION_CONFLICT = "توجد دعوة معلّقة لهذا البريد بالفعل"
INVITATION_NOT_FOUND = "الدعوة غير موجودة"
INVITATION_INVALID = "الدعوة منتهية أو ملغاة أو مستخدمة"
def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
def _invitation_json(i):
    expired = i.status == "pending" and _aware(i.expires_at) <= datetime.now(timezone.utc)
    return {"id": i.id, "email": i.email, "role": i.role, "status": "expired" if expired else i.status,
            "invited_by": i.invited_by, "expires_at": _aware(i.expires_at).isoformat(), "created_at": _aware(i.created_at).isoformat()}

@app.post("/api/companies/{company_id}/invitations", status_code=201)
def create_invitation(company_id: int, body: InvitationIn, ctx: TenantContext = Depends(members_manage)):
    user, db = ctx.user, ctx.db
    if body.role == "admin":
        ctx.require_audited("members.manage_admin", "منح صلاحية admin متاح لمالك الشركة فقط")
    email = str(body.email).lower()
    _lock_company(db, company_id)
    if db.query(Membership).join(User, User.id == Membership.user_id).filter(Membership.company_id == company_id, func.lower(User.email) == email).first():
        raise HTTPException(409, MEMBER_CONFLICT)
    now = datetime.now(timezone.utc)
    pending = db.query(MembershipInvitation).filter_by(company_id=company_id, email=email, status="pending").populate_existing().first()
    if pending is not None:
        if _aware(pending.expires_at) > now:
            raise HTTPException(409, INVITATION_CONFLICT)
        pending.status = "expired"; db.flush()
    raw = secrets.token_urlsafe(32)
    inv = MembershipInvitation(company_id=company_id, email=email, role=body.role, invited_by=user.id,
                               token_hash=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                               expires_at=now + timedelta(hours=body.expires_in_hours))
    try:
        with db.begin_nested():
            db.add(inv); db.flush()
    except IntegrityError:
        db.rollback(); raise HTTPException(409, INVITATION_CONFLICT)
    details = {"email": email, "role": body.role, "invitation_id": inv.id, "expires_at": _aware(inv.expires_at).isoformat()}
    audit(db, company_id, user.id, "member.invited", "invitation", inv.id, details)
    append_audit_event(db, company_id, user.id, "member.invited", "invitation", inv.id, details)
    db.commit()
    # No mailer exists: the raw token is returned ONCE to the inviter to hand over out-of-band; it is never stored or logged.
    return {**_invitation_json(inv), "token": raw, "message": "تم إنشاء الدعوة. سلّم الرمز للمدعو عبر قناة آمنة؛ لن يظهر مرة أخرى."}

@app.get("/api/companies/{company_id}/invitations")
def list_invitations(company_id: int, ctx: TenantContext = Depends(members_read)):
    rows = ctx.db.query(MembershipInvitation).filter_by(company_id=company_id, status="pending").order_by(MembershipInvitation.id).all()
    return [_invitation_json(i) for i in rows]

@app.delete("/api/companies/{company_id}/invitations/{invitation_id}")
def revoke_invitation(company_id: int, invitation_id: int, ctx: TenantContext = Depends(members_manage)):
    user, db = ctx.user, ctx.db
    _lock_company(db, company_id)
    inv = db.query(MembershipInvitation).filter_by(company_id=company_id, id=invitation_id).populate_existing().first()
    if inv is None:
        raise HTTPException(404, INVITATION_NOT_FOUND)
    if inv.role == "admin":
        ctx.require_audited("members.manage_admin", "إلغاء دعوة admin متاح لمالك الشركة فقط", {"invitation_id": invitation_id})
    if inv.status != "pending":
        raise HTTPException(409, INVITATION_INVALID)
    inv.status = "revoked"; inv.revoked_at = datetime.now(timezone.utc)
    details = {"email": inv.email, "role": inv.role, "invitation_id": inv.id}
    audit(db, company_id, user.id, "member.invitation_revoked", "invitation", inv.id, details)
    append_audit_event(db, company_id, user.id, "member.invitation_revoked", "invitation", inv.id, details)
    db.commit()
    return {"ok": True}

@app.post("/api/invitations/accept")
def accept_invitation(body: InvitationAcceptIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Accept an invitation as the authenticated user. The caller is not a member yet, so there is no tenant context:
    the row is found by the token hash (256-bit secret, unique; RLS org unset = unrestricted, as for every login-adjacent
    read), the e-mail must match the authenticated user (else the same 404 as an unknown token), and only THEN the session
    is scoped (`set_rls_org`) to the invitation's company for the locked, single-use state change + membership insert."""
    token_hash = hashlib.sha256(body.token.encode("utf-8")).hexdigest()
    with system_scope(db, "invitation_token_lookup"):     # only the secret hash selects the row; nothing else is exposed
        probe = db.query(MembershipInvitation).filter_by(token_hash=token_hash).first()
    if probe is None or probe.email != str(user.email).lower():
        raise HTTPException(404, INVITATION_NOT_FOUND)
    company_id = probe.company_id
    set_rls_org(db, company_id)
    _lock_company(db, company_id)
    inv = db.query(MembershipInvitation).filter_by(id=probe.id).populate_existing().with_for_update().first()   # single use under concurrency
    if inv is None or inv.status != "pending" or _aware(inv.expires_at) <= datetime.now(timezone.utc):
        raise HTTPException(410, INVITATION_INVALID)
    if db.query(Membership).filter_by(company_id=company_id, user_id=user.id).first():
        raise HTTPException(409, MEMBER_CONFLICT)
    try:
        with db.begin_nested():
            db.add(Membership(user_id=user.id, company_id=company_id, role=inv.role)); db.flush()
    except IntegrityError:
        db.rollback(); raise HTTPException(409, MEMBER_CONFLICT)
    inv.status = "accepted"; inv.accepted_at = datetime.now(timezone.utc); inv.accepted_user_id = user.id
    details = {"invitation_id": inv.id, "role": inv.role, "invited_by": inv.invited_by}
    audit(db, company_id, user.id, "member.invitation_accepted", "user", user.id, details)
    append_audit_event(db, company_id, user.id, "member.invitation_accepted", "user", user.id, details)
    db.commit()
    return {"company_id": company_id, "role": inv.role, "status": "accepted"}


@app.post("/api/companies/{company_id}/planning/generate")
def plan(company_id:int,body:GoalIn,ctx: TenantContext = Depends(tasks_manage)):
    user, db = ctx.user, ctx.db
    tasks,source,info=make_plan_ex(body.goal, "General planning", ["plan.generate"], db=db, company_id=company_id, user_id=user.id); created=[]
    for item in tasks:
        x=Task(company_id=company_id,title=item["title"],description=item["description"],priority=item["priority"],created_by=user.id); db.add(x); db.flush(); lifecycle.record_created(db,x,actor_user_id=user.id,source="legacy_planning", announce=True); created.append(task_json(x))
    audit(db,company_id,user.id,"plan.generated","plan","new",{"source":source,"task_count":len(created),"fallback_reason":info["reason"],"ai_request_id":info["request_id"]}); db.commit()
    return {"tasks":created,"source":source,"fallback_reason":info["reason"],"message":"تم إنشاء المهام؛ راجعها قبل التنفيذ"}


# ---- v0.3 business modules: CRM, projects, products, finance, knowledge, automation ----
class CustomerIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    email: str = Field(default="", max_length=320)
    phone: str = Field(default="", max_length=80)
    stage: Literal["lead", "qualified", "proposal", "customer", "lost"] = "lead"
    source: str = Field(default="", max_length=100)
    notes: str = Field(default="", max_length=5000)
class CustomerPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    email: str | None = Field(default=None, max_length=320)
    phone: str | None = Field(default=None, max_length=80)
    stage: Literal["lead", "qualified", "proposal", "customer", "lost"] | None = None
    source: str | None = Field(default=None, max_length=100)
    notes: str | None = Field(default=None, max_length=5000)
class ProjectIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    description: str = Field(default="", max_length=5000)
    status: Literal["planned", "active", "on_hold", "completed", "cancelled"] = "planned"
    owner_user_id: int | None = None
    start_at: datetime | None = None
    due_at: datetime | None = None
class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    status: Literal["planned", "active", "on_hold", "completed", "cancelled"] | None = None
    owner_user_id: int | None = None
    start_at: datetime | None = None
    due_at: datetime | None = None
class ProductIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    product_type: Literal["digital", "saas", "service"] = "digital"
    status: Literal["idea", "discovery", "development", "beta", "launched", "retired"] = "idea"
    description: str = Field(default="", max_length=5000)
    monthly_price: str = Field(default="0", max_length=40)
class ProductPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    product_type: Literal["digital", "saas", "service"] | None = None
    status: Literal["idea", "discovery", "development", "beta", "launched", "retired"] | None = None
    description: str | None = Field(default=None, max_length=5000)
    monthly_price: str | None = Field(default=None, max_length=40)
class FinanceIn(BaseModel):
    entry_type: Literal["income", "expense"]
    category: str = Field(default="general", max_length=100)
    description: str = Field(min_length=2, max_length=300)
    amount_minor: int = Field(gt=0, le=10**12)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    entry_date: datetime | None = None
class KnowledgeIn(BaseModel):
    title: str = Field(min_length=2, max_length=240)
    body: str = Field(min_length=1, max_length=50000)
    tags: list[str] = Field(default_factory=list, max_length=30)
class AutomationIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    trigger_event: Literal["task.created", "task.overdue", "task.completed"]
    action_type: Literal["notify_admin", "create_followup_task"]
    config: dict = Field(default_factory=dict)
    is_enabled: bool = False
class CommentIn(BaseModel):
    body: str = Field(min_length=1, max_length=5000)
class TaskStatusIn(BaseModel):
    status: Literal["in_progress", "completed"]


def _row_time(value):
    return value.isoformat() if value else None

def _assert_member_user(company_id: int, user_id: int | None, db: Session):
    if user_id is not None and not db.query(Membership).filter_by(company_id=company_id, user_id=user_id).first():
        raise HTTPException(422, "المستخدم المحدد ليس عضوًا في هذه الشركة")

def _admin(company_id: int, user: User, db: Session):
    return require_company(company_id, ("owner", "admin"), user, db)

@app.get("/api/companies/{company_id}/customers")
def list_customers(company_id: int, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0), stage: str | None = None, search: str | None = Query(None, max_length=200), ctx: TenantContext = Depends(crm_read)):
    user, db = ctx.user, ctx.db
    q = db.query(Customer).filter_by(company_id=company_id)
    if stage:
        if stage not in ("lead", "qualified", "proposal", "customer", "lost"): raise HTTPException(422, "مرحلة العميل غير صحيحة")
        q = q.filter(Customer.stage == stage)
    if search and search.strip():
        term = f"%{search.strip()}%"
        q = q.filter(or_(Customer.name.ilike(term), Customer.email.ilike(term), Customer.phone.ilike(term)))
    total = q.count(); rows = q.order_by(Customer.id.desc()).offset(offset).limit(limit).all()
    return {"items": [{"id":x.id,"name":x.name,"email":x.email,"phone":x.phone,"stage":x.stage,"source":x.source,"notes":x.notes,"created_at":_row_time(x.created_at)} for x in rows], "total":total,"limit":limit,"offset":offset}

@app.post("/api/companies/{company_id}/customers")
def create_customer(company_id: int, body: CustomerIn, ctx: TenantContext = Depends(crm_write)):
    user, db = ctx.user, ctx.db
    x = Customer(company_id=company_id, **body.model_dump()); db.add(x); db.flush(); audit(db,company_id,user.id,"customer.created","customer",x.id,{"stage":x.stage}); db.commit(); db.refresh(x)
    return {"id":x.id,"name":x.name,"email":x.email,"phone":x.phone,"stage":x.stage,"source":x.source,"notes":x.notes,"created_at":_row_time(x.created_at)}

@app.patch("/api/companies/{company_id}/customers/{customer_id}")
def update_customer(company_id: int, customer_id: int, body: CustomerPatch, ctx: TenantContext = Depends(crm_write)):
    user, db = ctx.user, ctx.db
    x=db.query(Customer).filter_by(company_id=company_id,id=customer_id).first()
    if not x: raise HTTPException(404,"العميل غير موجود")
    before={"stage":x.stage,"name":x.name}
    for k,v in body.model_dump(exclude_unset=True).items(): setattr(x,k,v)
    audit(db,company_id,user.id,"customer.updated","customer",x.id,{"before":before,"stage":x.stage}); db.commit(); db.refresh(x)
    return {"id":x.id,"name":x.name,"email":x.email,"phone":x.phone,"stage":x.stage,"source":x.source,"notes":x.notes,"created_at":_row_time(x.created_at)}

@app.get("/api/companies/{company_id}/projects")
def list_projects(company_id: int, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0), status: str | None = None, search: str | None = Query(None, max_length=200), ctx: TenantContext = Depends(projects_read)):
    user, db = ctx.user, ctx.db
    q = db.query(Project).filter_by(company_id=company_id)
    if status:
        if status not in ("planned", "active", "on_hold", "completed", "cancelled"):
            raise HTTPException(422, "حالة المشروع غير صحيحة")
        q = q.filter(Project.status == status)
    if search and search.strip():
        term = f"%{search.strip()}%"
        q = q.filter(or_(Project.name.ilike(term), Project.description.ilike(term)))
    total = q.count()
    rows = q.order_by(Project.id.desc()).offset(offset).limit(limit).all()
    return {"items": [{"id":x.id,"name":x.name,"description":x.description,"status":x.status,"owner_user_id":x.owner_user_id,"start_at":_row_time(x.start_at),"due_at":_row_time(x.due_at)} for x in rows], "total":total,"limit":limit,"offset":offset}

@app.post("/api/companies/{company_id}/projects")
def create_project(company_id: int, body: ProjectIn, ctx: TenantContext = Depends(projects_write)):
    user, db = ctx.user, ctx.db; _assert_member_user(company_id,body.owner_user_id,db)
    x=Project(company_id=company_id,**body.model_dump()); db.add(x); db.flush(); audit(db,company_id,user.id,"project.created","project",x.id); db.commit(); db.refresh(x)
    return {"id":x.id,"name":x.name,"description":x.description,"status":x.status,"owner_user_id":x.owner_user_id,"start_at":_row_time(x.start_at),"due_at":_row_time(x.due_at)}

@app.patch("/api/companies/{company_id}/projects/{project_id}")
def update_project(company_id: int, project_id: int, body: ProjectPatch, ctx: TenantContext = Depends(projects_write)):
    user, db = ctx.user, ctx.db; changes=body.model_dump(exclude_unset=True); _assert_member_user(company_id,changes.get("owner_user_id"),db)
    x=db.query(Project).filter_by(company_id=company_id,id=project_id).first()
    if not x: raise HTTPException(404,"المشروع غير موجود")
    for k,v in changes.items(): setattr(x,k,v)
    audit(db,company_id,user.id,"project.updated","project",x.id); db.commit(); db.refresh(x)
    return {"id":x.id,"name":x.name,"description":x.description,"status":x.status,"owner_user_id":x.owner_user_id,"start_at":_row_time(x.start_at),"due_at":_row_time(x.due_at)}

@app.get("/api/companies/{company_id}/products")
def list_products(company_id: int, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0), status: str | None = None, search: str | None = Query(None, max_length=200), ctx: TenantContext = Depends(products_read)):
    user, db = ctx.user, ctx.db
    q = db.query(Product).filter_by(company_id=company_id)
    if status:
        if status not in ("idea", "discovery", "development", "beta", "launched", "retired"):
            raise HTTPException(422, "حالة المنتج غير صحيحة")
        q = q.filter(Product.status == status)
    if search and search.strip():
        term = f"%{search.strip()}%"
        q = q.filter(or_(Product.name.ilike(term), Product.description.ilike(term), Product.product_type.ilike(term)))
    total = q.count()
    rows = q.order_by(Product.id.desc()).offset(offset).limit(limit).all()
    return {"items": [{"id":x.id,"name":x.name,"product_type":x.product_type,"status":x.status,"description":x.description,"monthly_price":x.monthly_price,"created_at":_row_time(x.created_at)} for x in rows], "total":total,"limit":limit,"offset":offset}

@app.post("/api/companies/{company_id}/products")
def create_product(company_id: int, body: ProductIn, ctx: TenantContext = Depends(products_write)):
    user, db = ctx.user, ctx.db; x=Product(company_id=company_id,**body.model_dump()); db.add(x); db.flush(); audit(db,company_id,user.id,"product.created","product",x.id); db.commit(); db.refresh(x)
    return {"id":x.id,"name":x.name,"product_type":x.product_type,"status":x.status,"description":x.description,"monthly_price":x.monthly_price}

@app.patch("/api/companies/{company_id}/products/{product_id}")
def update_product(company_id:int,product_id:int,body:ProductPatch, ctx: TenantContext = Depends(products_write)):
    user, db = ctx.user, ctx.db; x=db.query(Product).filter_by(company_id=company_id,id=product_id).first()
    if not x: raise HTTPException(404,"المنتج غير موجود")
    for k,v in body.model_dump(exclude_unset=True).items(): setattr(x,k,v)
    audit(db,company_id,user.id,"product.updated","product",x.id); db.commit(); db.refresh(x)
    return {"id":x.id,"name":x.name,"product_type":x.product_type,"status":x.status,"description":x.description,"monthly_price":x.monthly_price}

@app.get("/api/companies/{company_id}/finance")
def list_finance(company_id:int,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0),currency:str|None=None,start_date:datetime|None=None,end_date:datetime|None=None,search:str|None=Query(None,max_length=200), ctx: TenantContext = Depends(finance_read)):
    user, db = ctx.user, ctx.db
    q=db.query(FinanceEntry).filter_by(company_id=company_id)
    if currency:
        currency = currency.upper()
        if len(currency) != 3 or not currency.isalpha():
            raise HTTPException(422,"رمز العملة غير صالح")
        q=q.filter(FinanceEntry.currency == currency)
    if start_date and end_date and start_date > end_date:
        raise HTTPException(422,"تاريخ البداية يجب ألا يتجاوز تاريخ النهاية")
    if start_date: q=q.filter(FinanceEntry.entry_date >= start_date)
    if end_date: q=q.filter(FinanceEntry.entry_date <= end_date)
    if search and search.strip():
        term = f"%{search.strip()}%"
        q = q.filter(or_(FinanceEntry.description.ilike(term), FinanceEntry.category.ilike(term)))
    total=q.count(); rows=q.order_by(FinanceEntry.entry_date.desc(),FinanceEntry.id.desc()).offset(offset).limit(limit).all()
    aggregate_q=db.query(FinanceEntry.currency,FinanceEntry.entry_type,func.coalesce(func.sum(FinanceEntry.amount_minor),0)).filter_by(company_id=company_id)
    if currency: aggregate_q=aggregate_q.filter(FinanceEntry.currency == currency)
    if start_date: aggregate_q=aggregate_q.filter(FinanceEntry.entry_date >= start_date)
    if end_date: aggregate_q=aggregate_q.filter(FinanceEntry.entry_date <= end_date)
    if search and search.strip():
        term = f"%{search.strip()}%"
        aggregate_q=aggregate_q.filter(or_(FinanceEntry.description.ilike(term), FinanceEntry.category.ilike(term)))
    grouped=aggregate_q.group_by(FinanceEntry.currency,FinanceEntry.entry_type).all()
    totals_by_currency=finance_totals_by_currency(grouped)
    # Preserve the legacy field only when the result has one unambiguous currency.
    legacy_totals=next(iter(totals_by_currency.values())) if len(totals_by_currency)==1 else None
    return {"items":[{"id":x.id,"entry_type":x.entry_type,"category":x.category,"description":x.description,"amount_minor":x.amount_minor,"currency":x.currency,"entry_date":_row_time(x.entry_date)} for x in rows],"total":total,"limit":limit,"offset":offset,"totals":legacy_totals,"totals_by_currency":totals_by_currency}

@app.post("/api/companies/{company_id}/finance")
def create_finance(company_id:int,body:FinanceIn, ctx: TenantContext = Depends(finance_write)):
    user, db = ctx.user, ctx.db; currency=body.currency.upper()
    if not currency.isalpha(): raise HTTPException(422,"رمز العملة غير صالح")
    data=body.model_dump(); data["currency"]=currency
    if data["entry_date"] is None: data["entry_date"]=datetime.now().astimezone()
    x=FinanceEntry(company_id=company_id,created_by=user.id,**data); db.add(x); db.flush(); audit(db,company_id,user.id,"finance.created","finance_entry",x.id,{"type":x.entry_type,"amount_minor":x.amount_minor,"currency":x.currency}); db.commit(); db.refresh(x)
    return {"id":x.id,"entry_type":x.entry_type,"category":x.category,"description":x.description,"amount_minor":x.amount_minor,"currency":x.currency,"entry_date":_row_time(x.entry_date)}

@app.get("/api/companies/{company_id}/knowledge")
def search_knowledge(company_id:int,q:str="",limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0),user:User=Depends(current_user),db:Session=Depends(get_db)):
    require_company(company_id,ROLES,user,db); query=db.query(KnowledgeDocument).filter_by(company_id=company_id)
    if q.strip(): query=query.filter((KnowledgeDocument.title.ilike(f"%{q.strip()}%")) | (KnowledgeDocument.body.ilike(f"%{q.strip()}%")))
    total=query.count(); rows=query.order_by(KnowledgeDocument.id.desc()).offset(offset).limit(limit).all()
    return {"items":[{"id":x.id,"title":x.title,"body":x.body,"tags":json.loads(x.tags_json or "[]"),"created_by":x.created_by,"created_at":_row_time(x.created_at)} for x in rows],"total":total,"limit":limit,"offset":offset}

@app.post("/api/companies/{company_id}/knowledge")
def create_knowledge(company_id:int,body:KnowledgeIn,user:User=Depends(current_user),db:Session=Depends(get_db)):
    require_company(company_id,("owner","admin","manager","operator"),user,db); tags=[t.strip()[:60] for t in body.tags if t.strip()][:30]
    x=KnowledgeDocument(company_id=company_id,title=body.title,body=body.body,tags_json=json.dumps(tags,ensure_ascii=False),created_by=user.id); db.add(x); db.flush(); audit(db,company_id,user.id,"knowledge.created","knowledge_document",x.id); db.commit(); db.refresh(x)
    return {"id":x.id,"title":x.title,"tags":tags,"created_at":_row_time(x.created_at)}

@app.get("/api/companies/{company_id}/automations")
def list_automations(company_id:int,user:User=Depends(current_user),db:Session=Depends(get_db)):
    require_company(company_id,("owner","admin","manager"),user,db); rows=db.query(AutomationRule).filter_by(company_id=company_id).order_by(AutomationRule.id.desc()).all()
    return [{"id":x.id,"name":x.name,"trigger_event":x.trigger_event,"action_type":x.action_type,"config":json.loads(x.config_json or "{}"),"is_enabled":x.is_enabled} for x in rows]

@app.post("/api/companies/{company_id}/automations")
def create_automation(company_id:int,body:AutomationIn,user:User=Depends(current_user),db:Session=Depends(get_db)):
    require_company(company_id,("owner","admin"),user,db)
    # Only a small, explicit event/action allowlist is executable; arbitrary code is never accepted.
    if body.config.keys() - {"message", "followup_title", "followup_description"}: raise HTTPException(422,"إعدادات الأتمتة تحتوي مفاتيح غير مدعومة")
    if body.is_enabled and body.trigger_event != "task.created": raise HTTPException(422,"التشغيل الآلي متاح حاليًا لحدث إنشاء المهمة فقط؛ احفظ القاعدة معطّلة للأحداث الأخرى")
    if body.is_enabled and body.action_type == "create_followup_task" and not body.config.get("followup_title"): raise HTTPException(422,"يجب تحديد followup_title لإنشاء مهمة متابعة")
    x=AutomationRule(company_id=company_id,name=body.name,trigger_event=body.trigger_event,action_type=body.action_type,config_json=json.dumps(body.config,ensure_ascii=False),is_enabled=body.is_enabled,created_by=user.id); db.add(x); db.flush(); audit(db,company_id,user.id,"automation.created","automation_rule",x.id,{"enabled":x.is_enabled}); db.commit(); db.refresh(x)
    return {"id":x.id,"name":x.name,"trigger_event":x.trigger_event,"action_type":x.action_type,"config":body.config,"is_enabled":x.is_enabled}

@app.get("/api/companies/{company_id}/tasks/{task_id}/comments")
def list_task_comments(company_id:int,task_id:int,ctx: TenantContext = Depends(tasks_read)):
    user, db = ctx.user, ctx.db
    task=db.query(Task).filter_by(company_id=company_id,id=task_id).first()
    if not task: raise HTTPException(404,"المهمة غير موجودة")
    rows=db.query(TaskComment,User).join(User,User.id==TaskComment.user_id).filter(TaskComment.company_id==company_id,TaskComment.task_id==task_id).order_by(TaskComment.id.asc()).all()
    return [{"id":c.id,"user_id":c.user_id,"full_name":u.full_name,"body":c.body,"created_at":_row_time(c.created_at)} for c,u in rows]

@app.post("/api/companies/{company_id}/tasks/{task_id}/comments")
def create_task_comment(company_id:int,task_id:int,body:CommentIn,ctx: TenantContext = Depends(tasks_update)):
    user, db = ctx.user, ctx.db
    task=db.query(Task).filter_by(company_id=company_id,id=task_id).first()
    if not task: raise HTTPException(404,"المهمة غير موجودة")
    x=TaskComment(company_id=company_id,task_id=task_id,user_id=user.id,body=body.body); db.add(x); db.flush(); audit(db,company_id,user.id,"task.comment_added","task",task_id,{"comment_id":x.id}); db.commit(); db.refresh(x)
    return {"id":x.id,"task_id":task_id,"body":x.body,"created_at":_row_time(x.created_at)}

@app.get("/api/companies/{company_id}/agent-executions")
def list_agent_executions(company_id:int,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0),ctx: TenantContext = Depends(tasks_manage)):
    user, db = ctx.user, ctx.db; q=db.query(AgentExecution).filter_by(company_id=company_id); total=q.count(); rows=q.order_by(AgentExecution.id.desc()).offset(offset).limit(limit).all()
    return {"items":[{"id":x.id,"agent_id":x.agent_id,"requested_by":x.requested_by,"goal":x.goal,"status":x.status,"result":json.loads(x.result_json or "{}"),"error_message":x.error_message,"created_at":_row_time(x.created_at),"finished_at":_row_time(x.finished_at)} for x in rows],"total":total,"limit":limit,"offset":offset}


@app.get("/api/companies/{company_id}/notifications")
def list_notifications(company_id:int,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0),user:User=Depends(current_user),db:Session=Depends(get_db)):
    require_company(company_id,ROLES,user,db); set_rls_org(db,company_id); q=db.query(Notification).filter_by(company_id=company_id,user_id=user.id); total=q.count(); rows=q.order_by(Notification.id.desc()).offset(offset).limit(limit).all()
    return {"items":[{"id":x.id,"title":x.title,"body":x.body,"is_read":x.is_read,"created_at":_row_time(x.created_at)} for x in rows],"total":total,"limit":limit,"offset":offset}

@app.post("/api/companies/{company_id}/notifications/{notification_id}/read")
def mark_notification_read(company_id:int,notification_id:int,user:User=Depends(current_user),db:Session=Depends(get_db)):
    require_company(company_id,ROLES,user,db); set_rls_org(db,company_id); x=db.query(Notification).filter_by(company_id=company_id,user_id=user.id,id=notification_id).first()
    if not x: raise HTTPException(404,"الإشعار غير موجود")
    x.is_read=True; db.commit(); return {"id":x.id,"is_read":True}


@app.post("/api/companies/{company_id}/tasks/{task_id}/status")
def change_task_status(company_id:int,task_id:int,body:TaskStatusIn,ctx: TenantContext = Depends(tasks_update)):
    user, db = ctx.user, ctx.db; task=lifecycle.load_task_for_update(db,company_id,task_id)
    if not task: raise HTTPException(404,"المهمة غير موجودة")
    if task.status not in ("approved","in_progress"): raise HTTPException(409,"يجب اعتماد المهمة أولًا قبل بدء التنفيذ")
    if body.status=="completed" and task.status!="in_progress": raise HTTPException(409,"يجب أن تكون المهمة قيد التنفيذ قبل إكمالها")
    before=task.status
    if before!=body.status:     # in_progress -> in_progress is the legacy no-op: audited, no state change
        lifecycle.transition(db, task, lifecycle.EXECUTING if body.status=="in_progress" else lifecycle.COMPLETED, actor_user_id=user.id, operation="started" if body.status=="in_progress" else "completed")
    audit(db,company_id,user.id,"task.status_changed","task",task.id,{"from":before,"to":body.status}); db.commit(); db.refresh(task)
    return task_json(task)


@app.post("/api/companies/{company_id}/tasks/{task_id}/complete-after-review")
def complete_task_after_review(company_id: int, task_id: int, ctx: TenantContext = Depends(tasks_update)):
    """Complete a task only after a human confirms that an AI-generated work product was reviewed."""
    user, db = ctx.user, ctx.db
    task = lifecycle.load_task_for_update(db, company_id, task_id)
    if not task:
        raise HTTPException(404, "المهمة غير موجودة")
    if task.status != "in_progress":
        raise HTTPException(409, "يجب أن تكون المهمة قيد التنفيذ قبل اعتماد الإنجاز")
    output_marker = "مخرج مولّد بالذكاء الاصطناعي — يحتاج مراجعة بشرية قبل اعتماده:"
    reviewed_output = db.query(TaskComment).filter(
        TaskComment.company_id == company_id,
        TaskComment.task_id == task_id,
        TaskComment.body.startswith(output_marker),
    ).first()
    if not reviewed_output:
        raise HTTPException(409, "لا يوجد مخرج مولّد محفوظ لهذه المهمة. ولّد المخرج وراجعه أولًا.")
    previous = task.status
    lifecycle.transition(db, task, lifecycle.COMPLETED, actor_user_id=user.id, operation="completed_after_review",
                         details={"reviewed_output_comment_id": reviewed_output.id, "confirmation": "human_review_confirmed"})
    audit(db, company_id, user.id, "task.completed_after_review", "task", task.id,
          {"from": previous, "to": "completed", "reviewed_output_comment_id": reviewed_output.id,
           "confirmation": "human_review_confirmed"})
    db.commit()
    db.refresh(task)
    return {"task": task_json(task), "message": "تم اعتماد اكتمال المهمة بعد تأكيد المراجعة البشرية."}


class BulkTaskStartIn(BaseModel):
    task_ids: list[int] = Field(min_length=1, max_length=100)


class BulkTaskExecuteIn(BaseModel):
    task_ids: list[int] = Field(min_length=1, max_length=20)


class TaskLifecycleIn(BaseModel):
    task_ids: list[int] = Field(min_length=1, max_length=50)


TASK_OUTPUT_SYSTEM = "أنت مساعد تنفيذ مهام أعمال. أنشئ مخرجًا عمليًا قابلًا للمراجعة بناءً على عنوان المهمة ووصفها. لا تدّع تنفيذ إجراءات خارجية أو الوصول إلى أنظمة غير موصولة. إذا كانت المهمة تتطلب إجراءً خارجيًا، اكتب مسودة خطة وخطوات تحقق بدل ادعاء إنجاز الإجراء. اكتب بالعربية، وميّز الافتراضات والمعلومات الناقصة."
# Codes that are a refusal of the REQUEST (policy, emergency stop, budget, screening): no task is touched. Provider-level
# failures (provider_error, malformed_model_output, ...) stay per-task results as before.
_BULK_FAILURE_CODES = frozenset({"provider_error", "malformed_model_output", "response_too_large", "internal_error"})


@app.post("/api/companies/{company_id}/tasks/execute-bulk")
def execute_tasks_bulk(company_id: int, body: BulkTaskExecuteIn, ctx: TenantContext = Depends(tasks_update)):
    """Generate reviewable AI work products for selected tasks through the AI Gateway; does not perform external actions."""
    user, db = ctx.user, ctx.db
    ids = list(dict.fromkeys(body.task_ids))
    gw = _gateway(db)
    # Cheap pre-check with no side effects: with no provider registered nothing below can ever succeed.
    if not gw.describe_providers():
        raise HTTPException(503, {"code": "external_ai_disabled", "gateway_code": "no_authorized_provider", "request_id": None,
                                  "message": "External AI model execution is disabled; no AI provider is configured"})
    rows = db.query(Task).filter(Task.company_id == company_id, Task.id.in_(ids)).all()
    by_id = {row.id: row for row in rows}
    missing = [task_id for task_id in ids if task_id not in by_id]
    if missing:
        raise HTTPException(404, {"message": "بعض المهام غير موجودة في هذه الشركة", "task_ids": missing})
    blocked = [task_id for task_id in ids if by_id[task_id].status not in ("approved", "in_progress")]
    if blocked:
        raise HTTPException(409, {"message": "اعتمد المهام أولًا قبل توليد مخرجاتها", "task_ids": blocked})
    snapshot = {tid: (by_id[tid].title, by_id[tid].description, by_id[tid].priority) for tid in ids}

    # Phase A: model calls. The gateway commits its own evidence transactions, so this request has written nothing yet.
    outcomes: dict[int, tuple] = {}
    first_denial: GatewayDenied | None = None
    for task_id in ids:
        title, description, priority = snapshot[task_id]
        try:
            result = gw.infer(AIRequest(
                principal=Principal("user", str(user.id), str(company_id)), tenant_id=str(company_id),
                purpose="task_output", task_id=task_id, declared_classification=Classification.INTERNAL,
                messages=(Message("system", TASK_OUTPUT_SYSTEM, True),
                          Message("user", f"عنوان المهمة: {title}\nالوصف: {description or 'لا يوجد وصف'}\nالأولوية: {priority}\nأنشئ المخرج المطلوب لهذه المهمة.", False)),
                max_output_tokens=2048, temperature=0.2, timeout_seconds=float(max(5, min(int(settings.openai_timeout_seconds), 120)))))
            content = (result.text or "").strip()
            if not content:
                raise RuntimeError("عاد النموذج بمخرج فارغ")
            outcomes[task_id] = ("ok", content, provenance_summary(result.provenance))
        except GatewayDenied as d:
            if d.code in _BULK_FAILURE_CODES:
                outcomes[task_id] = ("failed", d.code, d.request_id)
            else:
                outcomes[task_id] = ("denied", d.code, d.request_id)
                first_denial = first_denial or d
        except Exception as exc:
            log.exception("AI task output generation failed for task_id=%s", task_id)
            outcomes[task_id] = ("failed", type(exc).__name__, None)
    if first_denial is not None and not any(v[0] == "ok" for v in outcomes.values()) \
            and all(v[0] == "denied" for v in outcomes.values()):
        # Nothing was produced and every task was refused by policy: controlled refusal BEFORE any task/comment write.
        status, detail = gateway_http_error(first_denial, gw, "task_output")
        raise HTTPException(status, detail)

    # Phase B: persist the successful outputs (comment + governed transition + legacy audit + chained audit with provenance).
    results = []
    for task_id in ids:
        task = by_id[task_id]
        kind, a, b = outcomes[task_id]
        if kind == "ok":
            prov = b
            footer = (f"\n\n— مصدر التوليد: {prov.get('provider')}/{prov.get('model')} · الطلب {prov.get('request_id')}"
                      f" · التصنيف {prov.get('classification')}")
            db.add(TaskComment(company_id=company_id, task_id=task.id, user_id=user.id,
                               body="مخرج مولّد بالذكاء الاصطناعي — يحتاج مراجعة بشرية قبل اعتماده:\n\n" + a + footer))
            if task.status == "approved":
                lifecycle.transition(db, task, lifecycle.EXECUTING, actor_user_id=user.id, operation="started",
                                     details={"source": "ai_output", "ai_request_id": prov.get("request_id")})
            details = {"model": prov.get("model"), "provider": prov.get("provider"), "ai_request_id": prov.get("request_id"),
                       "prompt": prov.get("prompt"), "usage": prov.get("usage"), "classification": prov.get("classification"),
                       "output_chars": len(a), "status": "review_required"}
            audit(db, company_id, user.id, "task.ai_output_generated", "task", task.id, details)
            append_audit_event(db, company_id, user.id, "task.ai_output_generated", "task", task.id, {**details, "provenance": prov})
            results.append({"task_id": task.id, "ok": True, "output": a, "status": "review_required",
                            "ai_request_id": prov.get("request_id")})
        else:
            audit(db, company_id, user.id, "task.ai_output_failed", "task", task.id, {"error_type": a, "ai_request_id": b})
            results.append({"task_id": task.id, "ok": False, "error": "تعذر توليد المخرج لهذه المهمة", "code": a, "ai_request_id": b})
    db.commit()
    return {"results": results, "count": len(results), "succeeded": sum(1 for r in results if r["ok"]),
            "failed": sum(1 for r in results if not r["ok"]),
            "message": "تم حفظ المخرجات الناجحة كملاحظات على المهام. راجعها قبل اعتبار العمل منجزًا."}


class InternalActionRunIn(BaseModel):
    task_ids: list[int] = Field(min_length=1, max_length=20)


def _parse_action_directive(text_value: str) -> dict[str, str] | None:
    """Parse explicit, human-authored ACTION directives; never infer writes from prose."""
    values: dict[str, str] = {}
    source = text_value or ""
    # Bound parser work and reject oversized directive payloads before any database write.
    if len(source) > 16000:
        return None
    field_limits = {
        "ACTION": 40, "ENTITY_ID": 20, "NAME": 200, "DESCRIPTION": 4000,
        "EMAIL": 320, "PHONE": 80, "STAGE": 40, "STATUS": 40,
        "PRODUCT_TYPE": 40, "PRICE": 40,
    }
    for line in source.splitlines():
        match = re.match(r"^\s*(ACTION|ENTITY_ID|NAME|DESCRIPTION|EMAIL|PHONE|STAGE|STATUS|PRODUCT_TYPE|PRICE)\s*:\s*(.*?)\s*$", line, re.I)
        if match:
            key, value = match.group(1).upper(), match.group(2).strip()
            # Reject ambiguous directives instead of silently letting the last value win.
            if key in values or len(value) > field_limits[key]:
                return None
            values[key] = value
    if values.get("ACTION") not in {"create_customer", "create_project", "create_product", "update_customer", "update_project", "update_product"}:
        return None
    return values


@app.post("/api/companies/{company_id}/tasks/preview-internal-actions")
def preview_internal_actions(company_id: int, body: InternalActionRunIn, ctx: TenantContext = Depends(tasks_read)):
    """Validate explicit internal action directives without writing to the database."""
    user, db = ctx.user, ctx.db
    ids = list(dict.fromkeys(body.task_ids))
    rows = db.query(Task).filter(Task.company_id == company_id, Task.id.in_(ids)).all()
    by_id = {row.id: row for row in rows}
    missing = [task_id for task_id in ids if task_id not in by_id]
    if missing:
        raise HTTPException(404, {"message": "بعض المهام غير موجودة في هذه الشركة", "task_ids": missing})
    results = []
    for task_id in ids:
        task = by_id[task_id]
        item = {"task_id": task.id, "title": task.title, "status": task.status, "valid": False, "action": None, "target_exists": None, "message": ""}
        if task.status not in ("approved", "in_progress"):
            item["message"] = "المهمة غير معتمدة أو ليست قيد التنفيذ."
        else:
            directive = _parse_action_directive(task.action_directive or "")
            if not directive:
                item["message"] = "لا يوجد توجيه ACTION صريح مدعوم."
            else:
                action = directive["ACTION"]
                item["action"] = action
                is_update = action.startswith("update_")
                name = directive.get("NAME", "")
                entity_id = directive.get("ENTITY_ID", "")
                valid = (bool(name) and len(name) <= 200) if not is_update else (entity_id.isdigit() and any(k in directive for k in ("NAME", "DESCRIPTION", "EMAIL", "PHONE", "STAGE", "STATUS", "PRODUCT_TYPE", "PRICE")))
                item["duplicate_name"] = False
                if valid and is_update:
                    model = {"customer": Customer, "project": Project, "product": Product}[action.removeprefix("update_")]
                    exists = db.query(model.id).filter(model.company_id == company_id, model.id == int(entity_id)).first() is not None
                    item["target_exists"] = exists
                    valid = exists
                elif valid:
                    model = {"create_customer": Customer, "create_project": Project, "create_product": Product}[action]
                    duplicate = db.query(model.id).filter(model.company_id == company_id, func.lower(model.name) == name.lower()).first() is not None
                    item["duplicate_name"] = duplicate
                    if duplicate:
                        valid = False
                        item["message"] = "يوجد سجل بالاسم نفسه داخل الشركة؛ غيّر الاسم أو استخدم إجراء تحديث صريحًا."
                item["valid"] = bool(valid)
                if not item["message"]:
                    item["message"] = "التوجيه صالح مبدئيًا؛ لم تُنفّذ أي كتابة." if valid else "التوجيه ناقص أو أن السجل المستهدف غير موجود ضمن الشركة."
        results.append(item)
    return {"items": results, "count": len(results), "valid": sum(1 for r in results if r["valid"]), "invalid": sum(1 for r in results if not r["valid"]), "message": "معاينة فقط؛ لم تُنشأ أو تُحدّث أي سجلات."}


@app.post("/api/companies/{company_id}/tasks/run-internal-actions")
def run_internal_actions(company_id: int, body: InternalActionRunIn, ctx: TenantContext = Depends(tasks_update)):
    """Run a narrow allowlist of explicit internal create/update actions. No AI interpretation or external calls."""
    user, db = ctx.user, ctx.db
    ids = list(dict.fromkeys(body.task_ids))
    tasks = db.query(Task).filter(Task.company_id == company_id, Task.id.in_(ids)).all()
    by_id = {task.id: task for task in tasks}
    missing = [task_id for task_id in ids if task_id not in by_id]
    if missing:
        raise HTTPException(404, {"message": "بعض المهام غير موجودة في هذه الشركة", "task_ids": missing})
    blocked = [task_id for task_id in ids if by_id[task_id].status not in ("approved", "in_progress")]
    if blocked:
        raise HTTPException(409, {"message": "اعتمد المهام أولًا قبل تنفيذ الإجراءات الداخلية", "task_ids": blocked})

    results = []
    for task_id in ids:
        task = by_id[task_id]
        directive = _parse_action_directive(task.action_directive or "")
        if not directive:
            results.append({"task_id": task.id, "ok": False, "status": "unsupported", "message": "لم تُنفّذ المهمة: أضف توجيهًا صريحًا في حقل الإجراء المنفصل."})
            audit(db, company_id, user.id, "task.internal_action_skipped", "task", task.id, {"reason": "missing_separate_action_directive"})
            continue
        action = directive["ACTION"]
        name = directive.get("NAME", "")
        is_update = action.startswith("update_")
        entity_id_raw = directive.get("ENTITY_ID", "")
        if (not is_update and not name) or (name and len(name) > 200):
            results.append({"task_id": task.id, "ok": False, "status": "invalid_directive", "message": "الحقل NAME مطلوب للإنشاء وبحد أقصى 200 حرف."})
            audit(db, company_id, user.id, "task.internal_action_failed", "task", task.id, {"action": action, "reason": "invalid_name"})
            continue
        if is_update and (not entity_id_raw.isdigit() or not any(k in directive for k in ("NAME", "DESCRIPTION", "EMAIL", "PHONE", "STAGE", "STATUS", "PRODUCT_TYPE", "PRICE"))):
            results.append({"task_id": task.id, "ok": False, "status": "invalid_directive", "message": "التحديث يتطلب ENTITY_ID رقميًا وحقلًا واحدًا على الأقل لتحديثه."})
            audit(db, company_id, user.id, "task.internal_action_failed", "task", task.id, {"action": action, "reason": "invalid_update_fields"})
            continue
        try:
            if is_update:
                entity_id = int(entity_id_raw)
                entity_type = action.removeprefix("update_")
                model = {"customer": Customer, "project": Project, "product": Product}[entity_type]
                item = db.query(model).filter(model.company_id == company_id, model.id == entity_id).first()
                if item is None:
                    raise ValueError("entity_not_found")
                if "NAME" in directive: item.name = name
                if entity_type == "customer":
                    if "EMAIL" in directive: item.email = directive["EMAIL"][:320]
                    if "PHONE" in directive: item.phone = directive["PHONE"][:80]
                    if "STAGE" in directive: item.stage = directive["STAGE"][:40]
                    if "DESCRIPTION" in directive: item.notes = directive["DESCRIPTION"][:4000]
                elif entity_type == "project":
                    if "STATUS" in directive: item.status = directive["STATUS"][:40]
                    if "DESCRIPTION" in directive: item.description = directive["DESCRIPTION"][:4000]
                else:
                    if "STATUS" in directive: item.status = directive["STATUS"][:40]
                    if "PRODUCT_TYPE" in directive: item.product_type = directive["PRODUCT_TYPE"][:40]
                    if "PRICE" in directive: item.monthly_price = directive["PRICE"][:40]
                    if "DESCRIPTION" in directive: item.description = directive["DESCRIPTION"][:4000]
                db.flush()
            elif action in ("create_customer", "create_project", "create_product"):
                # Re-check at execution time: preview is advisory and data may have changed.
                model = {"create_customer": Customer, "create_project": Project, "create_product": Product}[action]
                duplicate = db.query(model.id).filter(model.company_id == company_id, func.lower(model.name) == name.lower()).first()
                if duplicate:
                    results.append({"task_id": task.id, "ok": False, "status": "duplicate_name", "action": action, "message": "لم يُنشأ سجل مكرر: يوجد سجل بالاسم نفسه داخل الشركة."})
                    audit(db, company_id, user.id, "task.internal_action_skipped", "task", task.id, {"action": action, "reason": "duplicate_name"})
                    continue
                if action == "create_customer":
                    item = Customer(company_id=company_id, name=name, email=directive.get("EMAIL", "")[:320], phone=directive.get("PHONE", "")[:80], stage=directive.get("STAGE", "lead")[:40], notes=directive.get("DESCRIPTION", "")[:4000])
                elif action == "create_project":
                    item = Project(company_id=company_id, name=name, description=directive.get("DESCRIPTION", "")[:4000], status=directive.get("STATUS", "planned")[:40], owner_user_id=user.id)
                else:
                    item = Product(company_id=company_id, name=name, product_type=directive.get("PRODUCT_TYPE", "digital")[:40], status=directive.get("STATUS", "idea")[:40], description=directive.get("DESCRIPTION", "")[:4000], monthly_price=directive.get("PRICE", "0")[:40])
                db.add(item); db.flush(); entity_type = action.removeprefix("create_"); entity_id = item.id
            # Re-read the saved row after flush so the result reports persisted values,
            # not only the requested input. Keep completion under human review.
            db.flush()
            db.refresh(item)
            verified_fields = {"id": item.id, "name": getattr(item, "name", None)}
            if entity_type == "customer":
                verified_fields.update({"email": item.email, "phone": item.phone, "stage": item.stage, "description": item.notes})
            elif entity_type == "project":
                verified_fields.update({"status": item.status, "description": item.description})
            else:
                verified_fields.update({"status": item.status, "product_type": item.product_type, "price": item.monthly_price, "description": item.description})
            # Ensure requested values that were mapped to model columns match after refresh.
            field_map = {"NAME": "name", "EMAIL": "email", "PHONE": "phone", "STAGE": "stage", "STATUS": "status", "PRODUCT_TYPE": "product_type", "PRICE": "price"}
            verified = True
            for key, field in field_map.items():
                if key not in directive:
                    continue
                actual = verified_fields.get(field)
                expected = directive[key][:320 if key == "EMAIL" else 80 if key == "PHONE" else 40 if key in ("STAGE", "STATUS", "PRODUCT_TYPE", "PRICE") else 200]
                if actual != expected:
                    verified = False
                    break
            if "DESCRIPTION" in directive:
                actual_description = verified_fields.get("description")
                expected_description = directive["DESCRIPTION"][:4000]
                if actual_description != expected_description:
                    verified = False
            verb = "تحديث" if is_update else "إنشاء"
            output = f"تم {verb} {entity_type} داخليًا. المعرف: {entity_id}. نتيجة إعادة القراءة: {'نجحت' if verified else 'تحتاج إلى مراجعة'}\n\nالقيم المحفوظة:\n" + "\n".join(f"{key}: {value}" for key, value in verified_fields.items())
            db.add(TaskComment(company_id=company_id, task_id=task.id, user_id=user.id, body="نتيجة إجراء داخلي — لا تُعد المهمة مكتملة تلقائيًا:\n\n" + output))
            if task.status == "approved": lifecycle.transition(db, task, lifecycle.EXECUTING, actor_user_id=user.id, operation="started", details={"source": "internal_action"})
            result_status = "verified_review_required" if verified else "verification_mismatch_review_required"
            audit(db, company_id, user.id, "task.internal_action_executed", "task", task.id, {"action": action, "entity_type": entity_type, "entity_id": entity_id, "status": result_status, "verified": verified, "operation": "update" if is_update else "create"})
            results.append({"task_id": task.id, "ok": True, "verified": verified, "status": result_status, "action": action, "entity_type": entity_type, "entity_id": entity_id, "saved_values": verified_fields})
        except Exception as exc:
            log.exception("Internal action failed for task_id=%s", task.id)
            audit(db, company_id, user.id, "task.internal_action_failed", "task", task.id, {"action": action, "error_type": type(exc).__name__})
            results.append({"task_id": task.id, "ok": False, "status": "failed", "message": "تعذر تنفيذ الإجراء الداخلي."})
    db.commit()
    return {"results": results, "count": len(results), "succeeded": sum(1 for item in results if item["ok"]), "failed": sum(1 for item in results if not item["ok"]), "message": "نُفّذت الإجراءات الداخلية الصريحة فقط. راجع السجلات الناتجة؛ لم تُعلَن المهام مكتملة تلقائيًا."}


class TaskRoutingPreviewIn(BaseModel):
    task_ids: list[int] = Field(min_length=1, max_length=100)


@app.post("/api/companies/{company_id}/tasks/preview-routing")
def preview_task_routing(company_id: int, body: TaskRoutingPreviewIn, ctx: TenantContext = Depends(tasks_read)):
    """Preview heuristic routing without executing tasks or calling an AI provider."""
    user, db = ctx.user, ctx.db
    ids = list(dict.fromkeys(body.task_ids))
    rows = db.query(Task).filter(Task.company_id == company_id, Task.id.in_(ids)).all()
    by_id = {row.id: row for row in rows}
    missing = [task_id for task_id in ids if task_id not in by_id]
    if missing:
        raise HTTPException(404, {"message": "بعض المهام غير موجودة في هذه الشركة", "task_ids": missing})

    report_terms = ("report", "summary", "overview", "dashboard", "تقرير", "ملخص", "ملخصة", "موجز", "لوحة", "تحليل البيانات")
    results = []
    for task_id in ids:
        task = by_id[task_id]
        combined = f"{task.title} {task.description or ''}".casefold()
        eligible = task.status in ("approved", "in_progress")
        is_report = any(term in combined for term in report_terms)
        directive = _parse_action_directive(task.action_directive or "")
        if not eligible:
            route, reason = "blocked", "يجب اعتماد المهمة أو أن تكون قيد التنفيذ قبل معالجتها."
        elif directive:
            route, reason = "internal_action", "يوجد توجيه ACTION صريح لإجراء داخلي محدود؛ سيُنشئ سجلًا داخل الشركة بعد التحقق من الحقول."
        elif is_report:
            route, reason = "internal_report", "العنوان أو الوصف يحتوي على مؤشرات تقرير أو ملخص؛ راجع التصنيف قبل التشغيل."
        else:
            route, reason = "ai_work_product", "سيُطلب من نموذج الذكاء الاصطناعي إنشاء مخرج قابل للمراجعة؛ هذا لا ينفذ إجراءات خارجية."
        results.append({"task_id": task.id, "title": task.title, "status": task.status, "route": route, "eligible": eligible, "reason": reason})
    return {"items": results, "count": len(results), "executable": sum(1 for item in results if item["eligible"]), "blocked": sum(1 for item in results if not item["eligible"]), "message": "هذه معاينة فقط؛ لم تُعدّل حالات المهام ولم تُنشأ مخرجات."}


class InternalReportRunIn(BaseModel):
    task_ids: list[int] = Field(min_length=1, max_length=20)


@app.post("/api/companies/{company_id}/tasks/run-internal-reports")
def run_internal_reports(company_id: int, body: InternalReportRunIn, ctx: TenantContext = Depends(tasks_update)):
    """Generate deterministic reports from company data already stored in this application.

    This deliberately does not call external services or mark tasks completed. Only tasks
    whose title/description indicate a report or summary are processed.
    """
    user, db = ctx.user, ctx.db
    ids = list(dict.fromkeys(body.task_ids))
    tasks = db.query(Task).filter(Task.company_id == company_id, Task.id.in_(ids)).all()
    by_id = {task.id: task for task in tasks}
    missing = [task_id for task_id in ids if task_id not in by_id]
    if missing:
        raise HTTPException(404, {"message": "بعض المهام غير موجودة في هذه الشركة", "task_ids": missing})
    blocked = [task_id for task_id in ids if by_id[task_id].status not in ("approved", "in_progress")]
    if blocked:
        raise HTTPException(409, {"message": "اعتمد المهام أولًا قبل تشغيل التقارير", "task_ids": blocked})

    report_terms = ("report", "summary", "overview", "dashboard", "تقرير", "ملخص", "ملخصة", "موجز", "لوحة", "تحليل البيانات")
    results = []
    for task_id in ids:
        task = by_id[task_id]
        combined = f"{task.title} {task.description}".casefold()
        if not any(term in combined for term in report_terms):
            results.append({"task_id": task.id, "ok": False, "status": "unsupported", "message": "لم تُنفّذ المهمة: لا يبدو أنها طلب تقرير أو ملخص داخلي. استخدم أدوات التنفيذ المناسبة لنوع المهمة."})
            audit(db, company_id, user.id, "task.internal_report_skipped", "task", task.id, {"reason": "not_report_task"})
            continue

        task_counts = dict(db.query(Task.status, func.count(Task.id)).filter(Task.company_id == company_id).group_by(Task.status).all())
        customer_count = db.query(func.count(Customer.id)).filter(Customer.company_id == company_id).scalar() or 0
        project_rows = db.query(Project.status, func.count(Project.id)).filter(Project.company_id == company_id).group_by(Project.status).all()
        product_rows = db.query(Product.status, func.count(Product.id)).filter(Product.company_id == company_id).group_by(Product.status).all()
        finance_rows = db.query(FinanceEntry.currency, FinanceEntry.entry_type, func.sum(FinanceEntry.amount_minor)).filter(FinanceEntry.company_id == company_id).group_by(FinanceEntry.currency, FinanceEntry.entry_type).all()
        lines = [
            f"# {task.title}", "", "## ملخص بيانات الشركة", "",
            f"- تاريخ إنشاء التقرير: {datetime.now(timezone.utc).isoformat()}",
            f"- إجمالي المهام: {sum(task_counts.values())}",
            f"- العملاء المسجلون: {customer_count}",
            "", "## المهام حسب الحالة", ""
        ]
        if task_counts:
            lines.extend([f"- {status}: {count}" for status, count in sorted(task_counts.items())])
        else:
            lines.append("- لا توجد مهام مسجلة.")
        lines.extend(["", "## المشاريع حسب الحالة", ""])
        lines.extend([f"- {status}: {count}" for status, count in sorted(project_rows)] or ["- لا توجد مشاريع مسجلة."])
        lines.extend(["", "## المنتجات حسب الحالة", ""])
        lines.extend([f"- {status}: {count}" for status, count in sorted(product_rows)] or ["- لا توجد منتجات مسجلة."])
        lines.extend(["", "## الملخص المالي", "", "القيم بالوحدات الصغرى للعملة (مثل السنت)، وليست محوّلة إلى وحدات رئيسية."])
        if finance_rows:
            for currency, entry_type, total in sorted(finance_rows, key=lambda row: (row[0], row[1])):
                lines.append(f"- {currency} — {entry_type}: {int(total or 0)} وحدة صغرى")
        else:
            lines.append("- لا توجد قيود مالية مسجلة.")
        lines.extend(["", "## حدود التقرير", "", "هذا التقرير مبني على البيانات المحفوظة داخل AI Business OS فقط. لا يتضمن بيانات خارجية ولا يثبت تنفيذ إجراءات خارج النظام."])
        content = "مخرج تقرير داخلي مولّد من بيانات النظام — يحتاج مراجعة بشرية:\n\n" + "\n".join(lines)
        db.add(TaskComment(company_id=company_id, task_id=task.id, user_id=user.id, body=content))
        if task.status == "approved":
            lifecycle.transition(db, task, lifecycle.EXECUTING, actor_user_id=user.id, operation="started", details={"source": "internal_report"})
        audit(db, company_id, user.id, "task.internal_report_generated", "task", task.id,
              {"report_type": "company_snapshot", "status": "review_required", "customer_count": customer_count, "task_count": sum(task_counts.values())})
        results.append({"task_id": task.id, "ok": True, "status": "review_required", "report_type": "company_snapshot"})
    db.commit()
    return {"results": results, "count": len(results), "succeeded": sum(1 for item in results if item["ok"]),
            "skipped_or_failed": sum(1 for item in results if not item["ok"]),
            "message": "تم إنشاء التقارير الداخلية للمهام المناسبة. افتح المخرجات وراجعها؛ لم تُعلَن أي مهمة مكتملة تلقائيًا."}


class TaskExportIn(BaseModel):
    task_ids: list[int] = Field(min_length=1, max_length=50)


@app.post("/api/companies/{company_id}/tasks/export-bulk")
def export_task_outputs_bulk(company_id: int, body: TaskExportIn, ctx: TenantContext = Depends(tasks_read)):
    """Export selected tasks and their saved comments as a ZIP of Markdown files."""
    user, db = ctx.user, ctx.db
    ids = list(dict.fromkeys(body.task_ids))
    if len(ids) > 50:
        raise HTTPException(422, "يمكن تصدير 50 مهمة كحد أقصى في كل مرة")
    rows = db.query(Task).filter(Task.company_id == company_id, Task.id.in_(ids)).all()
    by_id = {row.id: row for row in rows}
    missing = [task_id for task_id in ids if task_id not in by_id]
    if missing:
        raise HTTPException(404, {"message": "بعض المهام غير موجودة في هذه الشركة", "task_ids": missing})
    buffer = io.BytesIO()
    manifest = []
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for task_id in ids:
            task = by_id[task_id]
            comments = (db.query(TaskComment, User).join(User, User.id == TaskComment.user_id)
                        .filter(TaskComment.company_id == company_id, TaskComment.task_id == task_id)
                        .order_by(TaskComment.id.asc()).all())
            safe_title = re.sub(r"[^a-zA-Z0-9_-]+", "-", task.title).strip("-")[:48] or "task"
            filename = f"tasks/task-{task.id}-{safe_title}.md"
            lines = [f"# {task.title}", "", f"- Task ID: {task.id}", f"- Status: {task.status}",
                     f"- Priority: {task.priority}", f"- Created: {task.created_at.isoformat() if task.created_at else ''}",
                     "", "## Description", task.description or "No description", "", "## Saved outputs and comments"]
            for comment, author in comments:
                lines.extend(["", f"### {author.full_name} — {comment.created_at.isoformat() if comment.created_at else ''}", "", comment.body])
            archive.writestr(filename, "\n".join(lines) + "\n")
            manifest.append({"task_id": task.id, "title": task.title, "status": task.status, "file": filename, "comments": len(comments)})
        archive.writestr("manifest.json", json.dumps({"company_id": company_id, "exported_by": user.id, "tasks": manifest}, ensure_ascii=False, indent=2))
    buffer.seek(0)
    audit(db, company_id, user.id, "task.outputs_exported", "task_bundle", company_id, {"task_ids": ids, "count": len(ids)})
    db.commit()
    return StreamingResponse(buffer, media_type="application/zip", headers={"Content-Disposition": f"attachment; filename=task-outputs-company-{company_id}.zip"})


@app.get("/api/companies/{company_id}/tasks/execution-history")
def task_execution_history(company_id: int, limit: int = 100, ctx: TenantContext = Depends(tasks_read)):
    """Return a company-scoped, read-only timeline of task execution attempts."""
    user, db = ctx.user, ctx.db
    limit = max(1, min(limit, 200))
    actions = ("task.ai_output_generated", "task.ai_output_failed", "task.internal_report_generated", "task.internal_report_skipped", "task.status_changed", "task.completed_after_review", "task.outputs_exported", "task.internal_action_executed", "task.internal_action_failed", "task.internal_action_skipped")
    rows = (db.query(AuditLog)
            .filter(AuditLog.company_id == company_id,
                    AuditLog.entity_type == "task",
                    AuditLog.action.in_(actions))
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(limit).all())
    result = []
    for row in rows:
        try:
            details = json.loads(row.details or "{}")
        except (TypeError, ValueError):
            details = {}
        result.append({
            "id": row.id, "task_id": row.entity_id, "action": row.action,
            "details": details, "created_at": row.created_at.isoformat() if row.created_at else None,
            "actor_user_id": row.actor_user_id,
        })
    return {"items": result, "count": len(result), "limit": limit}


@app.post("/api/companies/{company_id}/tasks/lifecycle-summary")
def task_lifecycle_summary(company_id: int, body: TaskLifecycleIn, ctx: TenantContext = Depends(tasks_read)):
    """Return an evidence-based lifecycle summary from current task status and audit events."""
    user, db = ctx.user, ctx.db
    ids = list(dict.fromkeys(body.task_ids))
    tasks = db.query(Task).filter(Task.company_id == company_id, Task.id.in_(ids)).all()
    by_id = {task.id: task for task in tasks}
    actions = ("task.ai_output_generated", "task.ai_output_failed", "task.internal_report_generated",
               "task.internal_report_skipped", "task.status_changed", "task.completed_after_review",
               "task.internal_action_executed", "task.internal_action_failed", "task.internal_action_skipped")
    rows = (db.query(AuditLog).filter(AuditLog.company_id == company_id,
            AuditLog.entity_type == "task", AuditLog.entity_id.in_([str(i) for i in ids]),
            AuditLog.action.in_(actions)).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).all())
    latest = {}
    counts = {i: 0 for i in ids}
    for row in rows:
        try: details = json.loads(row.details or "{}")
        except (TypeError, ValueError): details = {}
        tid = int(row.entity_id)
        counts[tid] = counts.get(tid, 0) + 1
        if tid not in latest:
            latest[tid] = {"action": row.action, "created_at": row.created_at.isoformat() if row.created_at else None, "details": details}
    items = []
    for tid in ids:
        task = by_id.get(tid)
        if not task:
            items.append({"task_id": tid, "found": False, "message": "المهمة غير موجودة ضمن الشركة الحالية"})
            continue
        event = latest.get(tid)
        if task.status == "completed":
            lifecycle = "completed_reviewed"
            meaning = "المهمة مسجلة مكتملة؛ راجع سجل الاعتماد للتحقق من المراجعة البشرية."
        elif task.status == "in_progress":
            lifecycle = "in_progress"
            meaning = "المهمة قيد التنفيذ؛ هذا لا يثبت اكتمال العمل."
        elif task.status == "approved":
            lifecycle = "approved_not_started"
            meaning = "المهمة معتمدة ولم يبدأ تنفيذها وفق الحالة الحالية."
        elif task.status == "pending":
            lifecycle = "awaiting_approval"
            meaning = "المهمة بانتظار الاعتماد."
        elif task.status == "rejected":
            lifecycle = "rejected"
            meaning = "المهمة مرفوضة."
        else:
            lifecycle = "unknown"
            meaning = "حالة المهمة غير معروفة لهذا الملخص."
        items.append({"task_id": tid, "found": True, "title": task.title, "task_status": task.status,
                      "lifecycle": lifecycle, "meaning": meaning, "audit_event_count": counts.get(tid, 0),
                      "latest_event": event, "completion_is_proven": bool(task.status == "completed" and event and event["action"] == "task.completed_after_review")})
    return {"items": items, "count": len(items), "source": "task_status_and_audit_log", "message": "الملخص مبني على الحالة وسجل التدقيق، ولا يثبت إنجاز عمل خارجي ما لم توجد أدلة تحقق خاصة به."}


@app.post("/api/companies/{company_id}/tasks/start-bulk")
def start_tasks_bulk(company_id: int, body: BulkTaskStartIn, ctx: TenantContext = Depends(tasks_update)):
    user, db = ctx.user, ctx.db
    ids = list(dict.fromkeys(body.task_ids))
    rows = db.query(Task).filter(Task.company_id == company_id, Task.id.in_(ids)).all()
    by_id = {row.id: row for row in rows}
    missing = [task_id for task_id in ids if task_id not in by_id]
    if missing:
        raise HTTPException(404, {"message": "بعض المهام غير موجودة في هذه الشركة", "task_ids": missing})
    not_approved = [task_id for task_id in ids if by_id[task_id].status not in ("approved", "in_progress")]
    if not_approved:
        raise HTTPException(409, {"message": "اعتمد المهام أولًا قبل بدء العمل عليها", "task_ids": not_approved})
    started = []
    for task_id in ids:
        task = by_id[task_id]
        if task.status == "approved":
            lifecycle.transition(db, task, lifecycle.EXECUTING, actor_user_id=user.id, operation="started", details={"source": "bulk_start"})
            audit(db, company_id, user.id, "task.status_changed", "task", task.id, {"from": "approved", "to": "in_progress", "source": "bulk_start"})
        started.append(task_json(task))
    db.commit()
    return {"started": started, "count": len(started), "message": "تم نقل المهام المعتمدة إلى حالة قيد التنفيذ. هذا الإجراء لا ينفذ العمل الخارجي تلقائيًا."}


@app.post("/api/companies")
def create_company(body:CompanyIn,user:User=Depends(current_user),db:Session=Depends(get_db)):
    company=Company(name=body.name.strip()); db.add(company); db.flush(); db.add(Membership(user_id=user.id,company_id=company.id,role="owner")); audit(db,company.id,user.id,"company.created","company",company.id,{"name":company.name}); db.commit(); db.refresh(company)
    return {"id":company.id,"name":company.name,"role":"owner"}

@app.delete("/api/companies/{company_id}/members/{user_id}")
def remove_member(company_id:int,user_id:int,ctx:TenantContext=Depends(members_manage)):
    user, db = ctx.user, ctx.db
    _lock_company(db, company_id)
    membership=_lock_memberships(db, company_id, [user_id]).get(user_id)
    if not membership: raise HTTPException(404,"العضو غير موجود")
    if membership.role=="owner": raise HTTPException(403,"لا يمكن حذف مالك الشركة؛ انقل الملكية عبر إجراء إداري مخصص")
    if user_id==user.id: raise HTTPException(403,"لا يمكنك إزالة عضويتك بنفسك")
    if membership.role == "admin":
        ctx.require_audited("members.manage_admin","إزالة مسؤول admin متاحة لمالك الشركة فقط",{"target_user_id":user_id})
    db.delete(membership); audit(db,company_id,user.id,"member.removed","user",user_id); db.commit(); return {"ok":True}

@app.delete("/api/companies/{company_id}/customers/{customer_id}")
def delete_customer(company_id:int,customer_id:int, ctx: TenantContext = Depends(crm_delete)):
    user, db = ctx.user, ctx.db; x=db.query(Customer).filter_by(company_id=company_id,id=customer_id).first()
    if not x: raise HTTPException(404,"العميل غير موجود")
    audit(db,company_id,user.id,"customer.deleted","customer",x.id,{"name":x.name}); db.delete(x); db.commit(); return {"ok":True}

@app.delete("/api/companies/{company_id}/projects/{project_id}")
def delete_project(company_id:int,project_id:int, ctx: TenantContext = Depends(projects_delete)):
    user, db = ctx.user, ctx.db; x=db.query(Project).filter_by(company_id=company_id,id=project_id).first()
    if not x: raise HTTPException(404,"المشروع غير موجود")
    audit(db,company_id,user.id,"project.deleted","project",x.id,{"name":x.name}); db.delete(x); db.commit(); return {"ok":True}

@app.delete("/api/companies/{company_id}/products/{product_id}")
def delete_product(company_id:int,product_id:int, ctx: TenantContext = Depends(products_delete)):
    user, db = ctx.user, ctx.db; x=db.query(Product).filter_by(company_id=company_id,id=product_id).first()
    if not x: raise HTTPException(404,"المنتج غير موجود")
    audit(db,company_id,user.id,"product.deleted","product",x.id,{"name":x.name}); db.delete(x); db.commit(); return {"ok":True}

# Registered last so current_user is defined; every /api/v1 route is tenant-scoped.
app.include_router(create_enterprise_router(current_user))
app.include_router(create_tasks_router(current_user))
app.include_router(create_agent_executions_router(current_user))
app.include_router(create_task_records_router(current_user))
app.include_router(create_kill_switch_router(current_user))
app.include_router(create_engineering_router(current_user, _gateway_kernel))
app.include_router(create_engineering_execution_router(current_user, _gateway_kernel))
app.include_router(create_ai_router(current_user))
app.include_router(create_ai_governance_router(current_user, _gateway_kernel))
app.include_router(create_factory_router(current_user))
app.include_router(create_ai_platform_router(current_user))
app.include_router(create_outbox_admin_router(current_user))
app.include_router(create_oidc_router(get_db, _issue_session, audit_user_security_event, oidc_rate_limiter))
