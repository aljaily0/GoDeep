/** Pure derivations for the Approvals decision queue. Inputs are real API payloads; nothing is invented. */
import type { Approval } from "./types";
import type { JourneyStep } from "../_journey/model";
import { ageParts } from "./time";

/**
 * Lifecycle state as far as the data carries it:
 *  pending  - status pending and not past expires_at (needs a human decision)
 *  expired  - status pending but expires_at passed (DERIVED here; the backend only reports it when someone tries to decide)
 *  granted  - decided "granted", not consumed yet (the decision may still be used once)
 *  consumed - granted and consumed_at set (single-use already spent)
 *  rejected - decided "rejected"
 *  other    - any status the UI does not know (shown as-is, never guessed)
 * The data has no "recommendation" or "proposed" stage; none is shown.
 */
export type ApprovalState = "pending" | "expired" | "granted" | "consumed" | "rejected" | "other";
export const APPROVAL_STATES: ApprovalState[] = ["pending", "granted", "consumed", "rejected", "expired"];

export function approvalState(a: Approval, now: Date = new Date()): ApprovalState {
  if (a.status === "pending") return a.expires_at && new Date(a.expires_at).getTime() <= now.getTime() ? "expired" : "pending";
  if (a.status === "granted") return a.consumed_at ? "consumed" : "granted";
  if (a.status === "rejected") return "rejected";
  return "other";
}

const created = (a: Approval) => new Date(a.created_at).getTime() || 0;
const decided = (a: Approval) => new Date(a.decided_at ?? a.created_at).getTime() || 0;

export interface QueueSections { needsDecision: Approval[]; awaitingUse: Approval[]; closed: Approval[] }
/**
 * Queue order: pending first, OLDEST first (longest waiting at the top); then granted-but-unused, oldest decision first
 * (they may still need to be consumed); then closed items (consumed, rejected, expired), newest first.
 */
export function buildQueue(items: Approval[], now: Date = new Date()): QueueSections {
  const needsDecision: Approval[] = [], awaitingUse: Approval[] = [], closed: Approval[] = [];
  for (const a of items) {
    const s = approvalState(a, now);
    if (s === "pending") needsDecision.push(a);
    else if (s === "granted") awaitingUse.push(a);
    else closed.push(a);
  }
  needsDecision.sort((x, y) => created(x) - created(y) || x.id.localeCompare(y.id));
  awaitingUse.sort((x, y) => decided(x) - decided(y) || x.id.localeCompare(y.id));
  closed.sort((x, y) => decided(y) - decided(x) || x.id.localeCompare(y.id));
  return { needsDecision, awaitingUse, closed };
}

export function countByState(items: Approval[], now: Date = new Date()): Record<ApprovalState, number> {
  const c: Record<ApprovalState, number> = { pending: 0, expired: 0, granted: 0, consumed: 0, rejected: 0, other: 0 };
  for (const a of items) c[approvalState(a, now)]++;
  return c;
}

/** Filter by derived state ("" = all) and a free-text query over operation, target and requester. */
export function filterApprovals(items: Approval[], state: string, query: string, now: Date = new Date()): Approval[] {
  const q = query.trim().toLowerCase();
  return items.filter((a) => {
    if (state && approvalState(a, now) !== state) return false;
    if (!q) return true;
    return [a.operation, a.target_type, a.target_id, `#${a.requested_by}`, a.id].some((v) => v.toLowerCase().includes(q));
  });
}

/** Why the current user cannot decide this request (null = they may try; the server still decides). */
export function decisionBlock(a: Approval, meId: number | null, canApprove: boolean): "own" | "noRight" | null {
  if (meId !== null && a.requested_by === meId) return "own";
  if (!canApprove) return "noRight";
  return null;
}

/** Lifecycle rows for the drawer, only from fields that exist. */
export interface FlowStep { key: "requested" | "decision" | "consumed" | "expiry"; at: string | null; by: number | null; tone: "done" | "bad" | "wait" | "idle" }
export function lifecycle(a: Approval, now: Date = new Date()): FlowStep[] {
  const s = approvalState(a, now);
  const steps: FlowStep[] = [{ key: "requested", at: a.created_at, by: a.requested_by, tone: "done" }];
  if (a.status === "granted" || a.status === "rejected") steps.push({ key: "decision", at: a.decided_at, by: a.decided_by, tone: a.status === "granted" ? "done" : "bad" });
  else steps.push({ key: "decision", at: null, by: null, tone: s === "expired" ? "bad" : "wait" });
  if (a.status === "granted") steps.push({ key: "consumed", at: a.consumed_at, by: a.consumed_by, tone: a.consumed_at ? "done" : "wait" });
  if (a.expires_at && (s === "pending" || s === "expired")) steps.push({ key: "expiry", at: a.expires_at, by: null, tone: s === "expired" ? "bad" : "wait" });
  return steps;
}

// ------------------------------------------------------------------------------------------------------ authority mirrors
/** backend ENGINEERING_OPERATION_PREFIX: requested and decided only by the engineering endpoints. */
export const ENGINEERING_PREFIX = "engineering.";
/** backend RESERVED_OPERATION_PREFIXES: cannot be consumed through /consume. */
export const CONSUME_RESERVED_PREFIXES = ["agent.result.", ENGINEERING_PREFIX];

export const isSelfRequest = (a: Approval, meId: number | null) => meId !== null && a.requested_by === meId;
export const requestReserved = (operation: string) => operation.trim().startsWith(ENGINEERING_PREFIX);
/** The backend treats a missing expires_at as expired. */
export const expiryPassed = (a: Approval, now: Date) => !a.expires_at || new Date(a.expires_at).getTime() <= now.getTime();

export type DecisionGate = "own" | "noRight" | "reserved" | "expired";
/** decisionBlock plus the other refusals the grant/reject endpoints are known to make. */
export function decisionGate(a: Approval, meId: number | null, canApprove: boolean, now: Date = new Date()): DecisionGate | null {
  const block = decisionBlock(a, meId, canApprove);
  if (block) return block;
  if (a.operation.startsWith(ENGINEERING_PREFIX)) return "reserved";
  return expiryPassed(a, now) ? "expired" : null;
}

export type ConsumeGate = "notUsable" | "reserved" | "noRight" | "expired";
export function consumeGate(a: Approval, canUpdate: boolean, now: Date = new Date()): ConsumeGate | null {
  if (a.status !== "granted" || a.consumed_at) return "notUsable";
  if (CONSUME_RESERVED_PREFIXES.some((p) => a.operation.startsWith(p))) return "reserved";
  if (expiryPassed(a, now)) return "expired";
  return canUpdate ? null : "noRight";
}

// ------------------------------------------------------------------------------------------------------ queue filter and counts
/** The server filters on the stored status only; derived states (expired, consumed) are narrowed on the client. */
export function serverStatusFor(state: string): "" | "pending" | "granted" | "rejected" {
  if (state === "pending" || state === "expired") return "pending";
  if (state === "granted" || state === "consumed") return "granted";
  return state === "rejected" ? "rejected" : "";
}

export interface ApprovalSummary { counts: Record<string, number>; total: number }
/**
 * Count on a filter segment. It is shown only when it is exact: from /approvals/summary where the segment is a stored
 * status, or from the loaded rows when every row of the matching server query is loaded.
 */
export function segmentCount(state: string, fetched: string, complete: boolean, loaded: Record<ApprovalState, number>, summary: ApprovalSummary | null): number | undefined {
  if (summary && state === "") return summary.total;
  if (summary && state === "rejected") return summary.counts.rejected ?? 0;
  const covers = fetched === "" || fetched === serverStatusFor(state);
  if (!complete || !covers) return undefined;
  return state === "" ? Object.values(loaded).reduce((n, v) => n + v, 0) : loaded[state as ApprovalState];
}

// ------------------------------------------------------------------------------------------------------ presentation
export function approvalTone(s: ApprovalState): "warning" | "success" | "error" | "neutral" | "info" {
  return s === "pending" ? "warning" : s === "granted" ? "success" : s === "consumed" ? "info" : s === "rejected" ? "error" : "neutral";
}

/** Time left until the deadline (null when the record has none or it cannot be read). */
export function timeLeft(a: Approval, now: Date): { passed: boolean; unit: "d" | "h" | "m" | "now"; n: number } | null {
  if (!a.expires_at) return null;
  const end = new Date(a.expires_at);
  if (isNaN(end.getTime())) return null;
  const passed = end.getTime() <= now.getTime();
  const parts = passed ? ageParts(a.expires_at, now) : ageParts(now.toISOString(), end);
  return parts ? { passed, ...parts } : null;
}

/** request -> decision -> use, from the record's own fields. */
export function approvalSteps(a: Approval, now: Date = new Date()): JourneyStep[] {
  const s = approvalState(a, now);
  const decided = a.status === "granted" || a.status === "rejected";
  return [
    { id: "requested", labelKey: "ap_step_requested", state: "done", at: a.created_at },
    { id: "decision", at: decided ? a.decided_at : null,
      labelKey: a.status === "granted" ? "ap_step_granted" : a.status === "rejected" ? "ap_step_rejected" : s === "expired" ? "ap_step_expiredNoDecision" : "ap_step_waiting",
      state: a.status === "granted" ? "done" : a.status === "rejected" || s === "expired" ? "failed" : s === "pending" ? "blocked" : "upcoming" },
    { id: "consumed", at: a.consumed_at, labelKey: a.consumed_at ? "ap_step_consumed" : "ap_step_notUsed",
      state: a.consumed_at ? "done" : a.status === "granted" ? "current" : "upcoming" },
  ];
}
