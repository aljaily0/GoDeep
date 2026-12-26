/**
 * Hand-written TypeScript mirrors of the backend /api/v1 JSON shapes.
 * Source of truth (read-only, may change): backend/app/enterprise_api.py (audit_json, approval_json),
 * backend/app/tasks_api.py (task_v1_json, TaskCreateIn), backend/app/agent_executions_api.py,
 * backend/app/agent_kernel.py (execution_json), backend/app/problem.py (problem+json),
 * backend/app/api.py (/api/me). Timestamps are ISO-8601 strings. Keep in sync manually.
 */
export type Role = "owner" | "admin" | "manager" | "operator" | "viewer";

export interface Membership { id: number; name: string; role: Role | string; status?: string | null }
export interface Me { id: number; email: string; full_name: string; mfa_enabled: boolean; companies: Membership[] }

export interface Page<T> { items: T[]; next_cursor: string | null }

export type TaskStatus = "pending" | "approved" | "rejected" | "in_progress" | "completed";
export type TaskPriority = "low" | "medium" | "high" | "urgent";
export interface Task {
  id: number; organization_id: number; title: string; description: string; status: TaskStatus | string;
  priority: TaskPriority | string; created_by: number | null; assigned_to: number | null;
  due_at: string | null; created_at: string | null; updated_at: string | null;
}
export interface TaskCreateIn {
  title: string; description?: string; priority?: TaskPriority; assigned_to?: number | null; due_at?: string | null;
}

export type ApprovalStatus = "pending" | "granted" | "rejected";
export interface Approval {
  id: string; organization_id: number; operation: string; target_type: string; target_id: string;
  artifact_digest: string; policy_version: string; status: ApprovalStatus | string;
  requested_by: number; decided_by: number | null; decision_reason: string | null;
  created_at: string; decided_at: string | null; expires_at: string | null;
  consumed_at: string | null; consumed_by: number | null;
}
export interface ApprovalRequestIn {
  operation: string; target_type: string; target_id: string; artifact_digest: string; policy_version: string;
  ttl_seconds?: number;
}
/** Grant/reject/consume bodies restate the full binding. */
export interface ApprovalDecisionIn {
  operation: string; target_type: string; target_id: string; artifact_digest: string; policy_version: string;
  reason?: string;
}

export interface AuditEvent {
  id: string | number; organization_id: number; seq: number; actor_user_id: number | null; action: string;
  target_type: string | null; target_id: string | null; details: Record<string, unknown>;
  correlation_id: string | null; occurred_at: string; prev_hash: string; event_hash: string;
}
export interface AuditVerifyResult {
  valid: boolean; checked: number; first_invalid_seq: number | null; reason?: string;
  sealed?: boolean; last_seq?: number | null; keyed_since_seq?: number | null; key_id?: string | null;
}

export type ExecutionStatus = "running" | "succeeded" | "failed" | "blocked";
export interface AgentExecution {
  id: number; organization_id: number; task_id: number; agent_id: string; agent_version: string;
  status: ExecutionStatus | string; error: string | null; output_refs: unknown[]; result_digest: string | null;
  trace_id: string | null; requested_by: string; approved_by_user_id: number | null; approval_id: string | null;
  approved_at: string | null; created_at: string; completed_at: string | null;
}
export interface ExecutionArtifact {
  id: string; ref: string; organization_id: number; task_id: number; execution_id: number | null; kind: string;
  media_type: string; size_bytes: number; sha256: string; classification: string; producer: string;
  provenance: Record<string, unknown>; created_at: string; content: string | null; json: unknown;
  content_withheld?: boolean;
}
export interface ExecutionCreateIn {
  task_id: number; agent_id: string; permissions: string[]; payload: Record<string, unknown>;
}

/** RFC 9457 problem+json as emitted by backend/app/problem.py. */
export interface ProblemBody {
  type?: string; title?: string; status?: number; detail?: string; instance?: string;
  correlation_id?: string; code?: string; errors?: { loc: string[]; msg: string; type: string }[];
}

/** GET /api/companies/{id}/workflow/overview (legacy /api route, tasks.read): true server-side counts. */
export interface WorkflowOverview { workflow: string; states: string[]; overdue_count: number; counts: Record<string, number> }
/** GET /api/v1/organizations/{id}/agent-kill-switch (agents.read). global_active is null in process-memory mode. */
export interface KillSwitchState { scope: string; organization_id: number; active: boolean; global_active: boolean | null; persistence: string }
/** GET /api/companies/{id}/notifications (any member): the caller's own notifications. */
export interface NotificationItem { id: number; title: string; body: string; is_read: boolean; created_at: string | null }
export interface NotificationList { items: NotificationItem[]; total: number; limit: number; offset: number }
/** GET /health and /health/ready (unauthenticated). */
export interface HealthLive { status: string; app?: string; version?: string }
export interface HealthReady { status: string; database?: string; version?: string }
