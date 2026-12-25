from datetime import datetime, timezone
from sqlalchemy import text, String, Text, Boolean, DateTime, ForeignKey, ForeignKeyConstraint, UniqueConstraint, CheckConstraint, Index, BigInteger, Integer, FetchedValue, Float
from sqlalchemy.orm import Mapped, mapped_column
from app.db import Base

def now_utc():
    return datetime.now(timezone.utc)

class User(Base):
    __tablename__ = "users"
    __table_args__ = (Index("uq_users_oidc_identity", "oidc_issuer", "oidc_subject", unique=True),)
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(160))
    password_hash: Mapped[str] = mapped_column(String(512))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Incrementing this value invalidates every previously issued access token.
    token_version: Mapped[int] = mapped_column(default=0, nullable=False)
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    mfa_secret_encrypted: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # OIDC single sign-on link (migration 0040): the provider's stable `sub` for this user, bound on first SSO login.
    oidc_issuer: Mapped[str | None] = mapped_column(String(512), nullable=True)
    oidc_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class AuthSession(Base):
    """Persistent registry for individually revocable bearer-token sessions."""
    __tablename__ = "auth_sessions"
    __table_args__ = (Index("ix_auth_sessions_user_created", "user_id", "created_at"),)
    session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    last_authenticated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ip_address: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    user_agent: Mapped[str] = mapped_column(String(512), default="", nullable=False)

class Company(Base):
    __tablename__ = "companies"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class Membership(Base):
    __tablename__ = "memberships"
    # Increment 10c (BC-4): exactly one owner per company, enforced by the database (migration 0036).
    __table_args__ = (UniqueConstraint("user_id", "company_id", name="uq_membership"),
                      Index("uq_memberships_one_owner", "company_id", unique=True,
                            sqlite_where=text("role = 'owner'"), postgresql_where=text("role = 'owner'")))
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(30), default="viewer")
    # Increment 10d: per-organization suspension (migration 0038). A suspended member is denied every resource of THIS company only.
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active", nullable=False)


class MembershipInvitation(Base):
    """Increment 10e (migration 0039): pending/accepted/revoked/expired invitation to join one company. Only the SHA-256 of the token is stored."""
    __tablename__ = "membership_invitations"
    __table_args__ = (Index("uq_membership_invitations_pending", "company_id", "email", unique=True,
                            sqlite_where=text("status = 'pending'"), postgresql_where=text("status = 'pending'")),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    role: Mapped[str] = mapped_column(String(30))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)   # pending|accepted|revoked|expired
    invited_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

class Department(Base):
    __tablename__ = "departments"
    __table_args__ = (UniqueConstraint("company_id", "name", name="uq_department_name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

class Agent(Base):
    __tablename__ = "agents"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id", ondelete="SET NULL"), nullable=True)
    name: Mapped[str] = mapped_column(String(120))
    purpose: Mapped[str] = mapped_column(Text, default="")
    allowed_tools_json: Mapped[str] = mapped_column(Text, default='["task.read"]')
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)

class Task(Base):
    __tablename__ = "tasks"
    # Task journey (migration 0042, app/task_lifecycle.py): `journey_state` is the precise lifecycle state; `status` keeps the
    # five legacy values and is DERIVED from it. The CHECK pins the mapping so the two can never disagree.
    __table_args__ = (Index("ix_tasks_company_status", "company_id", "status"),
                      UniqueConstraint("company_id", "id", name="uq_tasks_company_id_id"),   # target of tenant-aware FKs
                      CheckConstraint(
                          "journey_state IN ('CREATED','ANALYZING','PLANNING','AWAITING_APPROVAL','APPROVED','EXECUTING',"
                          "'VERIFYING','COMPLETED','REJECTED','FAILED','CANCELLED','EXPIRED') AND "
                          "((journey_state IN ('CREATED','ANALYZING','PLANNING','AWAITING_APPROVAL') AND status = 'pending') "
                          "OR (journey_state = 'APPROVED' AND status = 'approved') "
                          "OR (journey_state IN ('EXECUTING','VERIFYING') AND status = 'in_progress') "
                          "OR (journey_state = 'COMPLETED' AND status = 'completed') "
                          "OR (journey_state IN ('REJECTED','FAILED','CANCELLED','EXPIRED') AND status = 'rejected'))",
                          name="ck_tasks_journey_status"))
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(240))
    description: Mapped[str] = mapped_column(Text, default="")
    # Machine-action directives are stored separately from user/AI prose.
    action_directive: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="pending")
    journey_state: Mapped[str] = mapped_column(String(30), default="CREATED", server_default="CREATED", nullable=False)
    priority: Mapped[str] = mapped_column(String(20), default="medium")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    assigned_to: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    assigned_agent_id: Mapped[int | None] = mapped_column(ForeignKey("agents.id", ondelete="SET NULL"), nullable=True, index=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc)

class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(120))
    entity_type: Mapped[str] = mapped_column(String(80))
    entity_id: Mapped[str] = mapped_column(String(80))
    details: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

# Business modules introduced in v0.3. These are deliberately small, auditable primitives.
class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = (Index("ix_customers_company_stage", "company_id", "stage"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(320), default="")
    phone: Mapped[str] = mapped_column(String(80), default="")
    stage: Mapped[str] = mapped_column(String(40), default="lead")
    source: Mapped[str] = mapped_column(String(100), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc)

class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (Index("ix_projects_company_status", "company_id", "status"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(40), default="planned")
    owner_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class Product(Base):
    __tablename__ = "products"
    __table_args__ = (Index("ix_products_company_status", "company_id", "status"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    product_type: Mapped[str] = mapped_column(String(40), default="digital")
    status: Mapped[str] = mapped_column(String(40), default="idea")
    description: Mapped[str] = mapped_column(Text, default="")
    monthly_price: Mapped[str] = mapped_column(String(40), default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class FinanceEntry(Base):
    __tablename__ = "finance_entries"
    __table_args__ = (
        Index("ix_finance_company_entry_date", "company_id", "entry_date"),
        Index("ix_finance_company_entry_type", "company_id", "entry_type"),
        Index("ix_finance_company_currency_date", "company_id", "currency", "entry_date"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    entry_type: Mapped[str] = mapped_column(String(20)) # income or expense
    category: Mapped[str] = mapped_column(String(100), default="general")
    description: Mapped[str] = mapped_column(String(300))
    amount_minor: Mapped[int] = mapped_column(nullable=False) # integer minor units, e.g. cents
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    entry_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(240))
    body: Mapped[str] = mapped_column(Text)
    tags_json: Mapped[str] = mapped_column(Text, default="[]")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc)

class AutomationRule(Base):
    __tablename__ = "automation_rules"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    trigger_event: Mapped[str] = mapped_column(String(80))
    action_type: Mapped[str] = mapped_column(String(80))
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class AgentExecution(Base):
    __tablename__ = "agent_executions"
    __table_args__ = (Index("uq_agent_execution_request", "company_id", "request_id", unique=True),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)
    requested_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    goal: Mapped[str] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="queued")
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    error_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

class TaskComment(Base):
    __tablename__ = "task_comments"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(240))
    body: Mapped[str] = mapped_column(Text, default="")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class AICEOPlanApproval(Base):
    """Idempotency record for approved AI CEO plans."""
    __tablename__ = "ai_ceo_plan_approvals"
    __table_args__ = (UniqueConstraint("company_id", "request_id", name="uq_ai_ceo_plan_request"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    request_id: Mapped[str] = mapped_column(String(100), nullable=False)
    approved_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    result_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class RevokedToken(Base):
    """Access-token revocations used to implement explicit logout."""
    __tablename__ = "revoked_tokens"
    jti: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    revoked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class OidcAuthRequest(Base):
    """One in-flight OIDC authorization request (migration 0040): hashes of state + browser-binding cookie, plus the nonce and
    PKCE verifier. Single use (used_at), short lived. Global table (pre-authentication, not tenant data)."""
    __tablename__ = "oidc_auth_requests"
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    binding_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    code_verifier: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class OidcLoginCode(Base):
    """One-time code handed to the frontend (in a URL fragment) after a successful SSO callback; exchanged via POST for the
    session token. Only the SHA-256 is stored (migration 0040)."""
    __tablename__ = "oidc_login_codes"
    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class PasswordResetToken(Base):
    """Single-use password reset tokens; only token hashes are stored."""
    __tablename__ = "password_reset_tokens"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class SoftwareProject(Base):
    """Project workspace for the AI Software Factory; no code execution is performed by this record."""
    __tablename__ = "software_projects"
    __table_args__ = (Index("ix_software_projects_company_status", "company_id", "status"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    objective: Mapped[str] = mapped_column(Text, default="", nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="planning", nullable=False)
    requirements_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)

class SoftwareTask(Base):
    """Auditable work item assigned to a software role; execution is intentionally manual in v2.8.0."""
    __tablename__ = "software_tasks"
    __table_args__ = (Index("ix_software_tasks_company_project_status", "company_id", "project_id", "status"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("software_projects.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    role: Mapped[str] = mapped_column(String(40), default="developer", nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="backlog", nullable=False)
    priority: Mapped[str] = mapped_column(String(20), default="medium", nullable=False)
    dependencies_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)


class SoftwareTaskRun(Base):
    """Auditable execution request; this record does not run arbitrary code."""
    __tablename__ = "software_task_runs"
    __table_args__ = (UniqueConstraint("company_id", "request_id", name="uq_software_run_request"), Index("ix_software_runs_company_project", "company_id", "project_id", "created_at"))
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("software_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    task_id: Mapped[int] = mapped_column(ForeignKey("software_tasks.id", ondelete="CASCADE"), index=True, nullable=False)
    request_id: Mapped[str] = mapped_column(String(100), nullable=False)
    requested_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="awaiting_approval", nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(40), default="isolated_worker_required", nullable=False)
    approval_note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    result_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    artifact_path: Mapped[str] = mapped_column(String(1000), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)


class SoftwareTaskRunEvent(Base):
    """Append-only timeline event for a Software Factory run."""
    __tablename__ = "software_task_run_events"
    __table_args__ = (Index("ix_software_run_events_run_created", "run_id", "created_at", "id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True, nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("software_projects.id", ondelete="CASCADE"), index=True, nullable=False)
    run_id: Mapped[int] = mapped_column(ForeignKey("software_task_runs.id", ondelete="CASCADE"), index=True, nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    details_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class SoftwareRepairAttempt(Base):
    """Persistent, company/project-scoped repair evidence; never authorizes promotion."""
    __tablename__ = "software_repair_attempts"
    __table_args__ = (
        UniqueConstraint("company_id", "project_id", "run_id", "attempt", name="uq_repair_attempt_run"),
        Index("ix_repair_attempt_project_created", "company_id", "project_id", "created_at", "id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("software_projects.id", ondelete="CASCADE"), nullable=False, index=True)
    run_id: Mapped[str] = mapped_column(String(100), nullable=False)
    attempt: Mapped[int] = mapped_column(nullable=False)
    outcome: Mapped[str] = mapped_column(String(30), nullable=False, default="unverified")
    before_fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True)
    after_fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True)
    estimated_cost_usd: Mapped[float | None] = mapped_column(nullable=True)
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class SoftwareRepairCycleReport(Base):
    """Sanitized, tenant-scoped summary for one Software Factory run."""
    __tablename__ = "software_repair_cycle_reports"
    __table_args__ = (
        UniqueConstraint("company_id", "project_id", "run_id", name="uq_repair_cycle_report_run"),
        Index("ix_repair_cycle_report_project_created", "company_id", "project_id", "created_at", "id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("software_projects.id", ondelete="CASCADE"), nullable=False, index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("software_task_runs.id", ondelete="CASCADE"), nullable=False)
    report_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)


# --- Enterprise core (Phase 1, increment 1) ---------------------------------
# The existing `companies` table is the tenant/organization. Every table below
# carries organization_id (FK -> companies.id) and is only reachable through the
# tenant-context dependency in app.enterprise_api.

class EnterpriseAuditEvent(Base):
    """Append-only, per-organization hash-chained audit event."""
    __tablename__ = "enterprise_audit_events"
    __table_args__ = (UniqueConstraint("organization_id", "seq", name="uq_enterprise_audit_org_seq"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True, nullable=False)
    seq: Mapped[int] = mapped_column(nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(120), nullable=False)
    target_type: Mapped[str] = mapped_column(String(80), nullable=False)
    target_id: Mapped[str] = mapped_column(String(80), nullable=False)
    details: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    correlation_id: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    prev_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    event_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # migration 0029: NULL/NULL = legacy unkeyed SHA-256; 'hmac-sha256' + key id = keyed (docs/02-roadmap/increments/backend/AUDIT_INTEGRITY_INCREMENT_6.md)
    hash_alg: Mapped[str | None] = mapped_column(String(20), nullable=True)
    hash_key_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class EnterpriseApproval(Base):
    """Approval bound to exact operation, target, artifact digest and policy version."""
    __tablename__ = "enterprise_approvals"
    __table_args__ = (Index("ix_enterprise_approvals_org_status", "organization_id", "status"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True, nullable=False)
    operation: Mapped[str] = mapped_column(String(120), nullable=False)
    target_type: Mapped[str] = mapped_column(String(80), nullable=False)
    target_id: Mapped[str] = mapped_column(String(80), nullable=False)
    artifact_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    requested_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    decision_reason: Mapped[str] = mapped_column(String(1000), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class EnterpriseAuditHead(Base):
    """Chain head (seq + hash) per organization, kept apart from the events so tail truncation is detectable."""
    __tablename__ = "enterprise_audit_heads"
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), primary_key=True)
    seq: Mapped[int] = mapped_column(nullable=False)
    event_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    # Keyed head seal (migration 0031, V6-01/V6-02): HMAC over (org, seq, event_hash, head_key_id, keyed_since_seq).
    # NULL on heads that were never written while a key was configured ("unsealed").
    head_key_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    head_mac: Mapped[str | None] = mapped_column(String(64), nullable=True)
    keyed_since_seq: Mapped[int | None] = mapped_column(nullable=True)   # every event with seq >= this MUST be keyed


class EnterpriseAuditKeyBoundary(Base):
    """Key rotation boundary per organization chain (migration 0037, V6-13): the seq at which `key_id` first signed an
    event, authenticated with a MAC under that same key so a holder of only an OLDER key cannot forge or move it."""
    __tablename__ = "enterprise_audit_key_boundaries"
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), primary_key=True)
    key_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    from_seq: Mapped[int] = mapped_column(nullable=False)
    mac: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class OutboxEvent(Base):
    """Transactional outbox: written in the same transaction as the state change."""
    __tablename__ = "outbox_events"
    # uq_outbox_aggregate_seq (migration 0050) is the BACKSTOP of the per-aggregate ordering lock: a bypassed lock yields a duplicate
    # version that fails instead of silently reordering.
    __table_args__ = (Index("ix_outbox_unpublished", "published_at", "created_at"),
                      UniqueConstraint("organization_id", "aggregate_type", "aggregate_id", "aggregate_seq", name="uq_outbox_aggregate_seq"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(120), nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(80), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(80), nullable=False)
    payload: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    correlation_id: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # relay ordering / poison handling (migration 0028): seq is a PostgreSQL sequence default (NULL on SQLite tests)
    seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True, server_default=FetchedValue())
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    dead_lettered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # per-aggregate version 1,2,3... assigned under the aggregate lock (max+1). NULL only for rows written before migration 0050
    # that the backfill could not reach (none after upgrade) or by older code.
    aggregate_seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class ConsumerAggregateCursor(Base):
    """Consumer version check (migration 0050): the last aggregate_seq a consumer processed for one aggregate. Tenant table, FORCE RLS.
    Updated in the SAME transaction as the handler's side effect and the inbox row."""
    __tablename__ = "consumer_aggregate_cursors"
    consumer_name: Mapped[str] = mapped_column(String(80), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), primary_key=True)
    aggregate_type: Mapped[str] = mapped_column(String(80), primary_key=True)
    aggregate_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class ProcessedEvent(Base):
    """Consumer inbox (migration 0050): ONE row per (consumer, event) whose handler side effect committed. Written in the same
    transaction as that side effect, so a redelivered event finds the row and the handler never runs twice. Append-only."""
    __tablename__ = "processed_events"
    consumer_name: Mapped[str] = mapped_column(String(80), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(120), nullable=False)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class OutboxRequeueEvent(Base):
    """Append-only evidence of every platform-operator attempt to requeue a dead-lettered outbox event (migration 0050). Platform-wide
    (no RLS, like ai_platform_provider_events): only the platform router reads or writes it. Holds no event payload."""
    __tablename__ = "outbox_requeue_events"
    __table_args__ = (CheckConstraint("outcome IN ('applied','denied','failed')", name="ck_outbox_requeue_events_outcome"),
                      UniqueConstraint("actor_user_id", "idempotency_key", name="uq_outbox_requeue_actor_key"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    outbox_event_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    organization_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    actor_role: Mapped[str] = mapped_column(String(30), nullable=False)
    outcome: Mapped[str] = mapped_column(String(10), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")
    previous_attempts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    previous_last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (UniqueConstraint("organization_id", "user_id", "scope", "key", name="uq_idempotency_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    scope: Mapped[str] = mapped_column(String(80), nullable=False)
    key: Mapped[str] = mapped_column(String(200), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_status: Mapped[int] = mapped_column(nullable=False)
    response_body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class KernelAgentExecution(Base):
    """One governed run of an aurora kernel agent on a task (written in the same transaction as its audit/outbox)."""
    __tablename__ = "kernel_agent_executions"
    __table_args__ = (Index("ix_kernel_exec_org_id", "organization_id", "id"),
                      UniqueConstraint("organization_id", "id", name="uq_kernel_exec_org_id"))   # tenant-aware FK target
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="RESTRICT"), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(100), nullable=False)
    agent_version: Mapped[str] = mapped_column(String(40), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)  # running|succeeded|failed|blocked|cancelled (no DB constraint)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_refs: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    result_digest: Mapped[str | None] = mapped_column(String(80), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    requested_by_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    requested_by_id: Mapped[str] = mapped_column(String(200), nullable=False)
    approved_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    approval_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Execution identity (migration 0049): traceability only. NULL on rows that predate it / have no workflow.
    workflow_instance_id: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    policy_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


# --- Task journey persistence (migration 0042, Phase 1; see docs/01-architecture/data-architecture/TASK_LIFECYCLE_PERSISTENCE.md) -------------------
# Every table carries organization_id and a tenant-aware composite FK, so a row can never point at another tenant's task.
class TaskEvent(Base):
    """Immutable transition history of a task (append-only; the database rejects UPDATE/DELETE)."""
    __tablename__ = "task_events"
    __table_args__ = (
        UniqueConstraint("task_id", "seq", name="uq_task_events_task_seq"),
        ForeignKeyConstraint(["organization_id", "task_id"], ["tasks.company_id", "tasks.id"],
                             name="fk_task_events_task", ondelete="RESTRICT"),
        Index("ix_task_events_org_occurred", "organization_id", "occurred_at"))
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    operation: Mapped[str] = mapped_column(String(40), nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(30), nullable=True)
    to_state: Mapped[str] = mapped_column(String(30), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    to_status: Mapped[str] = mapped_column(String(30), nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    actor_kind: Mapped[str] = mapped_column(String(20), default="user", server_default="user", nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    details: Mapped[str] = mapped_column(Text, default="{}", server_default="{}", nullable=False)
    correlation_id: Mapped[str] = mapped_column(String(100), default="", server_default="", nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class TaskPlan(Base):
    """A versioned plan for a task (no producer until Phase 3)."""
    __tablename__ = "task_plans"
    __table_args__ = (
        UniqueConstraint("task_id", "version", name="uq_task_plans_task_version"),
        UniqueConstraint("organization_id", "id", name="uq_task_plans_org_id"),
        ForeignKeyConstraint(["organization_id", "task_id"], ["tasks.company_id", "tasks.id"],
                             name="fk_task_plans_task", ondelete="RESTRICT"))
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="proposed", server_default="proposed", nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    model_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    prompt_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    content_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    details: Mapped[str] = mapped_column(Text, default="{}", server_default="{}", nullable=False)   # Phase 3: full plan document (JSON)


class TaskStep(Base):
    __tablename__ = "task_steps"
    __table_args__ = (
        UniqueConstraint("plan_id", "position", name="uq_task_steps_plan_position"),
        ForeignKeyConstraint(["organization_id", "plan_id"], ["task_plans.organization_id", "task_plans.id"],
                             name="fk_task_steps_plan", ondelete="RESTRICT"),
        ForeignKeyConstraint(["organization_id", "task_id"], ["tasks.company_id", "tasks.id"],
                             name="fk_task_steps_task", ondelete="RESTRICT"))
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    plan_id: Mapped[int] = mapped_column(Integer, nullable=False)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    role: Mapped[str] = mapped_column(String(60), default="", server_default="", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending", nullable=False)
    depends_on: Mapped[str] = mapped_column(Text, default="[]", server_default="[]", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)
    details: Mapped[str] = mapped_column(Text, default="{}", server_default="{}", nullable=False)   # Phase 3: step fields beyond the columns (JSON)


class ExecutionArtifact(Base):
    """Immutable output of an agent execution (append-only). classification: public|internal|confidential|restricted."""
    __tablename__ = "execution_artifacts"
    __table_args__ = (
        UniqueConstraint("execution_id", "kind", name="uq_execution_artifacts_exec_kind"),
        UniqueConstraint("organization_id", "id", name="uq_execution_artifacts_org_id"),
        ForeignKeyConstraint(["organization_id", "task_id"], ["tasks.company_id", "tasks.id"],
                             name="fk_execution_artifacts_task", ondelete="RESTRICT"),
        ForeignKeyConstraint(["organization_id", "execution_id"],
                             ["kernel_agent_executions.organization_id", "kernel_agent_executions.id"],
                             name="fk_execution_artifacts_execution", ondelete="RESTRICT"),
        Index("ix_execution_artifacts_org_task", "organization_id", "task_id"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False)
    execution_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(60), nullable=False)
    media_type: Mapped[str] = mapped_column(String(100), default="text/plain", server_default="text/plain", nullable=False)
    content: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    classification: Mapped[str] = mapped_column(String(20), default="internal", server_default="internal", nullable=False)
    producer: Mapped[str] = mapped_column(String(200), default="", server_default="", nullable=False)
    provenance: Mapped[str] = mapped_column(Text, default="{}", server_default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class VerificationRecord(Base):
    """Immutable verdict about an artifact / execution (append-only; no producer until Phase 3)."""
    __tablename__ = "verification_records"
    __table_args__ = (
        CheckConstraint("verdict IN ('pass','fail','error')", name="ck_verification_records_verdict"),
        ForeignKeyConstraint(["organization_id", "task_id"], ["tasks.company_id", "tasks.id"],
                             name="fk_verification_records_task", ondelete="RESTRICT"),
        ForeignKeyConstraint(["organization_id", "execution_id"],
                             ["kernel_agent_executions.organization_id", "kernel_agent_executions.id"],
                             name="fk_verification_records_execution", ondelete="RESTRICT"),
        ForeignKeyConstraint(["organization_id", "artifact_id"],
                             ["execution_artifacts.organization_id", "execution_artifacts.id"],
                             name="fk_verification_records_artifact", ondelete="RESTRICT"),
        Index("ix_verification_records_org_task", "organization_id", "task_id"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False)
    execution_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    artifact_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    verifier: Mapped[str] = mapped_column(String(200), nullable=False)
    verifier_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    subject_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    verdict: Mapped[str] = mapped_column(String(10), nullable=False)
    findings: Mapped[str] = mapped_column(Text, default="[]", server_default="[]", nullable=False)
    evidence: Mapped[str] = mapped_column(Text, default="{}", server_default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class KernelConsumedDecision(Base):
    """Single-use trust decisions (aurora DecisionLedgerStore). Platform-wide like kernel_manifests: the port carries no
    tenant and the ids are unguessable digests, so the table has no RLS (documented in docs/01-architecture/data-architecture/TASK_LIFECYCLE_PERSISTENCE.md)."""
    __tablename__ = "kernel_consumed_decisions"
    decision_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class WorkflowHistoryEvent(Base):
    """Append-only, hash-chained workflow event log (aurora WorkflowHistoryStore). tenant_id is the aurora tenant id
    (a string, = str(organization id)); RLS compares it with app.current_org_id as text."""
    __tablename__ = "workflow_history_events"
    # PK leads with tenant_id: two tenants may use the same instance id and can never collide with (or probe) each other.
    tenant_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    type: Mapped[str] = mapped_column(String(80), nullable=False)
    data: Mapped[str] = mapped_column(Text, nullable=False)
    ts: Mapped[str] = mapped_column(String(64), nullable=False)
    prev_hash: Mapped[str] = mapped_column(String(64), default="", server_default="", nullable=False)
    hash: Mapped[str] = mapped_column(String(64), nullable=False)


class WorkflowActivityResult(Base):
    """Activity-result memo, insert-only first-write-wins (aurora WorkflowHistoryStore.put_activity_result)."""
    __tablename__ = "workflow_activity_results"
    tenant_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    key: Mapped[str] = mapped_column(String(400), primary_key=True)
    result: Mapped[str] = mapped_column(Text, nullable=False)


# --- AI Gateway persistence (migration 0044, Phase 2; see docs/01-architecture/ai-architecture/AI_GATEWAY_INTEGRATION.md) -------------------------------
class AITenantPolicy(Base):
    """Per-organization AI policy (JSON of aurora TenantAIPolicy). No row = no external dispatch (default deny)."""
    __tablename__ = "ai_tenant_policies"
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True)
    policy_json: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class AIUsageRecord(Base):
    """One row per gateway request (allowed, denied or failed). Metadata only: never prompt or response text.
    Append-only (the database rejects UPDATE/DELETE)."""
    __tablename__ = "ai_usage_records"
    __table_args__ = (
        ForeignKeyConstraint(["organization_id", "task_id"], ["tasks.company_id", "tasks.id"],
                             name="fk_ai_usage_records_task", ondelete="RESTRICT"),
        Index("ix_ai_usage_records_org_created", "organization_id", "created_at"))
    request_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    execution_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    principal: Mapped[str] = mapped_column(String(250), nullable=False)
    purpose: Mapped[str] = mapped_column(String(60), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(60), nullable=True)
    model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    location: Mapped[str | None] = mapped_column(String(10), nullable=True)
    classification_declared: Mapped[str] = mapped_column(String(20), nullable=False)
    classification_effective: Mapped[str] = mapped_column(String(20), nullable=False)
    decision: Mapped[str] = mapped_column(String(10), nullable=False)        # allowed | denied
    outcome: Mapped[str] = mapped_column(String(10), nullable=False)         # success | denied | failed
    error_category: Mapped[str | None] = mapped_column(String(60), nullable=True)   # gateway code when not success
    input_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cached_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    usage_source: Mapped[str] = mapped_column(String(10), nullable=False)    # provider | estimate | none
    cost_estimated: Mapped[float | None] = mapped_column(Float(53), nullable=True)
    cost_reported: Mapped[float | None] = mapped_column(Float(53), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    latency_ms: Mapped[float | None] = mapped_column(Float(53), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    trace_id: Mapped[str] = mapped_column(String(100), default="", server_default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class AIBudgetCounter(Base):
    """Tenant (per UTC month) and task token/cost counters. `reserved_*` = in-flight reservations, `used_*` = settled.
    Updated only by the gateway ledger under SELECT ... FOR UPDATE. scope='tenant': scope_key='' and period='YYYY-MM';
    scope='task': scope_key='task:<id>' and period=''."""
    __tablename__ = "ai_budget_counters"
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True)
    scope: Mapped[str] = mapped_column(String(10), primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(100), primary_key=True)
    period: Mapped[str] = mapped_column(String(10), primary_key=True)
    reserved_tokens: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    used_tokens: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    reserved_cost: Mapped[float] = mapped_column(Float(53), default=0.0, server_default="0", nullable=False)
    used_cost: Mapped[float] = mapped_column(Float(53), default=0.0, server_default="0", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class AIPromptVersion(Base):
    """Governed prompt versions (aurora PromptStore). PLATFORM-WIDE, no tenant column and no RLS, like kernel_manifests:
    prompts are platform assets bound to agents/purposes, not tenant data, and the PromptStore port carries no tenant.
    APPROVED rows are immutable in the database (only approved -> retired, nothing else); retired rows are frozen."""
    __tablename__ = "ai_prompt_versions"
    name: Mapped[str] = mapped_column(String(200), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    model_id: Mapped[str] = mapped_column(String(200), nullable=False)
    owner: Mapped[str] = mapped_column(String(200), nullable=False)
    digest: Mapped[str] = mapped_column(String(100), nullable=False)
    registered_by: Mapped[str] = mapped_column(String(200), nullable=False)
    agent_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    model_requirements_json: Mapped[str] = mapped_column(Text, default="[]", server_default="[]", nullable=False)
    input_schema_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_schema_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    classification_floor: Mapped[str] = mapped_column(String(20), default="public", server_default="public", nullable=False)
    injection_notes: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    status: Mapped[str] = mapped_column(String(10), default="draft", server_default="draft", nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
    approved_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    eval_score: Mapped[float | None] = mapped_column(Float(53), nullable=True)
    eval_dataset_digest: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


# --- Engineering Intelligence (migration 0045, Phase 3; see docs/01-architecture/ai-architecture/ENGINEERING_INTELLIGENCE.md) ------------------------
class EngineeringRepository(Base):
    """A repository an organization may inspect, registered by an authorized admin. It stores only the ROOT KEY (an
    operator-configured AURORA_REPO_ROOTS entry) and a path RELATIVE to that root: absolute paths live in server
    configuration only. Every use re-checks status, tenant, the root's organization allow-list and the path."""
    __tablename__ = "engineering_repositories"
    __table_args__ = (
        UniqueConstraint("organization_id", "name", name="uq_engineering_repositories_org_name"),
        UniqueConstraint("organization_id", "id", name="uq_engineering_repositories_org_id"),
        CheckConstraint("classification IN ('public','internal','confidential','restricted')",
                        name="ck_engineering_repositories_classification"),
        CheckConstraint("status IN ('active','disabled')", name="ck_engineering_repositories_status"))
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    provider: Mapped[str] = mapped_column(String(20), default="local", server_default="local", nullable=False)
    root_key: Mapped[str] = mapped_column(String(64), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(500), nullable=False)
    classification: Mapped[str] = mapped_column(String(20), default="internal", server_default="internal", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active", nullable=False)
    # Phase 4+5 (migration 0046): server-side execution profile id; NULL = governed execution is refused for this repository
    execution_profile: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)


# --- AI Governance persistence (migration 0047; see docs/01-architecture/ai-architecture/AI_GOVERNANCE_API.md) --------------------------------------
class AIModelApproval(Base):
    """Per-organization activation of a configured model. No row = not approved (a newly configured model is never active)."""
    __tablename__ = "ai_model_approvals"
    __table_args__ = (UniqueConstraint("organization_id", "provider_id", "model_id", name="uq_ai_model_approvals_org_model"),
                      CheckConstraint("status IN ('approved','disabled')", name="ck_ai_model_approvals_status"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    provider_id: Mapped[str] = mapped_column(String(60), nullable=False)
    model_id: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    capabilities_verified: Mapped[str | None] = mapped_column(Text, nullable=True)      # JSON
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    note: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")


class AIEgressPolicy(Base):
    """Per-organization Egress Firewall + public retrieval policy. No row = disabled (default deny)."""
    __tablename__ = "ai_egress_policies"
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    allowed_categories: Mapped[str] = mapped_column(Text, nullable=False, default="[]")      # JSON lists below
    max_query_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=200, server_default="200")
    allowed_providers: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    allowed_url_hosts: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    private_terms: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    retrieval_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    retrieval_sources: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class AIEgressAudit(Base):
    """Append-only egress / retrieval evidence. NEVER stores the private original request: only the normalized public query
    (when allowed), its sha256 and length, decision and detector names."""
    __tablename__ = "ai_egress_audit"
    __table_args__ = (Index("ix_ai_egress_audit_org_created", "organization_id", "created_at"),
                      CheckConstraint("kind IN ('query','retrieval')", name="ck_ai_egress_audit_kind"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision: Mapped[str] = mapped_column(String(30), nullable=False)
    category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    normalized_query: Mapped[str | None] = mapped_column(Text, nullable=True)
    query_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    query_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reasons: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    detections: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    provider: Mapped[str | None] = mapped_column(String(60), nullable=True)
    host: Mapped[str | None] = mapped_column(String(255), nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    final_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    license: Mapped[str | None] = mapped_column(Text, nullable=True)                           # JSON
    policy_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


# --- AI provider controls + public-query confirmations (migration 0048) -------------------------------------------------------------------------
class AIProviderTenantControl(Base):
    """Per-organization provider switch (tenant scope ONLY; never affects another tenant and never overrides a global disable)."""
    __tablename__ = "ai_provider_tenant_controls"
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True)
    provider_id: Mapped[str] = mapped_column(String(60), primary_key=True)
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    reason: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class AIProviderGlobalControl(Base):
    """Platform-wide provider switch. PLATFORM-WIDE (no tenant column, no RLS); written only by the Platform Operator route."""
    __tablename__ = "ai_provider_global_controls"
    provider_id: Mapped[str] = mapped_column(String(60), primary_key=True)
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    reason: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class AIPlatformProviderEvent(Base):
    """Append-only evidence of every platform-scope provider control attempt (a platform action has no tenant audit chain)."""
    __tablename__ = "ai_platform_provider_events"
    __table_args__ = (CheckConstraint("outcome IN ('applied','denied')", name="ck_ai_platform_provider_events_outcome"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider_id: Mapped[str] = mapped_column(String(60), nullable=False)
    scope: Mapped[str] = mapped_column(String(10), nullable=False, default="platform")
    outcome: Mapped[str] = mapped_column(String(10), nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    actor_role: Mapped[str] = mapped_column(String(30), nullable=False)
    previous_state: Mapped[str | None] = mapped_column(String(20), nullable=True)
    new_state: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reason: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")
    correlation_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class AIPublicQueryConfirmation(Base):
    """Single-use, short-lived, server-side binding of ONE explicit user confirmation to the exact normalized public query,
    its destination (provider + model), the tenant and the user. Holds only the already firewall-approved public query."""
    __tablename__ = "ai_public_query_confirmations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    query_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    normalized_query: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(40), nullable=False)
    provider_id: Mapped[str] = mapped_column(String(60), nullable=False)
    model_id: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(60), nullable=True)


# --- Software Product Manufacturing Center (migration 0052; see docs/05-development/software-factory/) -----------------------------------------------
# Every table carries organization_id; children reference parents through tenant-aware composite FKs so a row can never point
# at another tenant's product, version, task or repository. factory_events and factory_trace_links are append-only.
class FactoryProduct(Base):
    """A software product being manufactured. Distinct from the commercial `products` catalogue row, which it may link to."""
    __tablename__ = "factory_products"
    __table_args__ = (
        UniqueConstraint("organization_id", "key", name="uq_factory_products_org_key"),
        UniqueConstraint("organization_id", "id", name="uq_factory_products_org_id"),
        ForeignKeyConstraint(["organization_id", "repository_id"],
                             ["engineering_repositories.organization_id", "engineering_repositories.id"],
                             name="fk_factory_products_repository", ondelete="RESTRICT"),
        CheckConstraint("status IN ('draft','active','on_hold','retired','cancelled')", name="ck_factory_products_status"),
        CheckConstraint("classification IN ('public','internal','confidential','restricted')",
                        name="ck_factory_products_classification"),
        CheckConstraint("workflow_revision >= 0", name="ck_factory_products_revision"))
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True, nullable=False)
    key: Mapped[str] = mapped_column(String(60), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    family: Mapped[str] = mapped_column(String(40), nullable=False)
    workflow_template: Mapped[str] = mapped_column(String(40), nullable=False)
    workflow_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft", nullable=False)
    classification: Mapped[str] = mapped_column(String(20), default="internal", server_default="internal", nullable=False)
    business_product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"), nullable=True)
    legacy_software_project_id: Mapped[int | None] = mapped_column(ForeignKey("software_projects.id", ondelete="SET NULL"),
                                                                    nullable=True)
    repository_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)


class FactoryProductVersion(Base):
    __tablename__ = "factory_product_versions"
    __table_args__ = (
        UniqueConstraint("organization_id", "product_id", "version", name="uq_factory_versions_product_version"),
        UniqueConstraint("organization_id", "id", name="uq_factory_versions_org_id"),
        ForeignKeyConstraint(["organization_id", "product_id"], ["factory_products.organization_id", "factory_products.id"],
                             name="fk_factory_versions_product", ondelete="RESTRICT"),
        CheckConstraint("status IN ('draft','in_manufacturing','release_candidate','released','superseded','withdrawn')",
                        name="ck_factory_versions_status"))
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True, nullable=False)
    product_id: Mapped[int] = mapped_column(Integer, nullable=False)
    version: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft", nullable=False)
    notes: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class FactoryJob(Base):
    """One station run of a product within a workflow revision. Status changes only through app.factory_service."""
    __tablename__ = "factory_jobs"
    __table_args__ = (
        UniqueConstraint("organization_id", "product_id", "workflow_revision", "station_id", name="uq_factory_jobs_station_rev"),
        UniqueConstraint("organization_id", "id", name="uq_factory_jobs_org_id"),
        ForeignKeyConstraint(["organization_id", "product_id"], ["factory_products.organization_id", "factory_products.id"],
                             name="fk_factory_jobs_product", ondelete="RESTRICT"),
        ForeignKeyConstraint(["organization_id", "version_id"],
                             ["factory_product_versions.organization_id", "factory_product_versions.id"],
                             name="fk_factory_jobs_version", ondelete="RESTRICT"),
        ForeignKeyConstraint(["organization_id", "task_id"], ["tasks.company_id", "tasks.id"],
                             name="fk_factory_jobs_task", ondelete="RESTRICT"),
        CheckConstraint("status IN ('pending','ready','running','waiting','blocked','failed','completed','cancelled')",
                        name="ck_factory_jobs_status"),
        CheckConstraint("attempt >= 0 AND max_attempts >= 1 AND attempt <= max_attempts", name="ck_factory_jobs_attempts"),
        Index("ix_factory_jobs_org_station_status", "organization_id", "station_id", "status"))
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    product_id: Mapped[int] = mapped_column(Integer, nullable=False)
    version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    station_id: Mapped[str] = mapped_column(String(3), nullable=False)
    workflow_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, server_default="3", nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    assignee_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    assignee_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc, nullable=False)


class FactoryTraceLink(Base):
    """One edge of the traceability graph (append-only). Node ids are strings so any record type can be referenced."""
    __tablename__ = "factory_trace_links"
    __table_args__ = (
        UniqueConstraint("organization_id", "product_id", "from_type", "from_id", "relation", "to_type", "to_id",
                         name="uq_factory_trace_links_edge"),
        ForeignKeyConstraint(["organization_id", "product_id"], ["factory_products.organization_id", "factory_products.id"],
                             name="fk_factory_trace_links_product", ondelete="RESTRICT"),
        Index("ix_factory_trace_links_org_product", "organization_id", "product_id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    product_id: Mapped[int] = mapped_column(Integer, nullable=False)
    from_type: Mapped[str] = mapped_column(String(30), nullable=False)
    from_id: Mapped[str] = mapped_column(String(64), nullable=False)
    relation: Mapped[str] = mapped_column(String(30), nullable=False)
    to_type: Mapped[str] = mapped_column(String(30), nullable=False)
    to_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)


class FactoryEvent(Base):
    """Manufacturing event history (append-only): the source of the control-room timeline and product movement."""
    __tablename__ = "factory_events"
    __table_args__ = (
        UniqueConstraint("organization_id", "seq", name="uq_factory_events_org_seq"),
        ForeignKeyConstraint(["organization_id", "product_id"], ["factory_products.organization_id", "factory_products.id"],
                             name="fk_factory_events_product", ondelete="RESTRICT"),
        Index("ix_factory_events_org_product", "organization_id", "product_id"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True)                 # = outbox event id
    organization_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)                     # per-organization order
    product_id: Mapped[int] = mapped_column(Integer, nullable=False)
    version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    station_id: Mapped[str | None] = mapped_column(String(3), nullable=True)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    result: Mapped[str] = mapped_column(String(30), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    details: Mapped[str] = mapped_column(Text, default="{}", server_default="{}", nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, nullable=False)
