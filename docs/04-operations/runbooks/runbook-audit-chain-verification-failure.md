# Runbook: audit chain verification failure

Detection: the distributed worker runs a periodic sweep (`AUDIT_VERIFY_INTERVAL_SECONDS`, default 900 in the compose files; `backend/app/integrity_jobs.py`) over every organization and exposes `aurora_audit_chain_invalid_orgs`, `aurora_audit_chain_unverifiable_orgs`, `aurora_audit_chain_last_verified_timestamp_seconds` and `aurora_audit_chain_verifications_total{result}` on the `aurora-relay` scrape job. Alerts (`observability/prometheus/rules/aurora-domain-alerts.yml`, group `aurora_domain_integrity`): `AuroraAuditChainInvalid` (critical, page), `AuroraAuditChainUnverifiable` (warning), `AuroraAuditChainVerificationStale` (warning; also fires when the job is disabled). The worker log lines `audit chain INVALID` / `audit chain UNVERIFIABLE` carry `organization_id`, `reason`, `first_invalid_seq`. Manual check: `GET /api/v1/organizations/{organization_id}/audit-events/verify` (permission `audit.read`); a failure is a **200 response with `"valid": false`**, not an HTTP error. The restore drill (`ha/dr-drill/restore_drill.sh`) also verifies every organization's chain after a restore.

Treat every `valid:false` as a potential security incident until proven to be a data-handling accident.

## 1. What the check does (`enterprise_core.py:164-185`)
Streams all events of one organization ordered by `seq` and requires: contiguous `seq` starting at 1, `prev_hash` equal to the previous `event_hash`, and `event_hash` equal to SHA-256 of the canonical JSON (`compute_event_hash`, `:119-125`). Then it compares the tail with the separately stored head row (`enterprise_audit_heads`). Results: `{"valid":false,"checked":N,"first_invalid_seq":S}` or with `"reason":"head_mismatch"` (tail truncated or head altered). The hash is unkeyed SHA-256: someone who can rewrite both tables consistently is not detected (documented limitation; external anchoring/HMAC is future work).

## 2. Immediate actions (do not modify audit data)
1. Preserve evidence: do not run any UPDATE/DELETE on `enterprise_audit_events` / `enterprise_audit_heads`. ORM-level guards block edits (`enterprise_core.py:188-203`), but raw SQL by a privileged role is possible; assume whoever could do that is in scope.
2. Take a restricted-access snapshot immediately: `pg_dump --format=custom --table=enterprise_audit_events --table=enterprise_audit_heads --table=outbox_events <db>` stored read-only, with its sha256.
3. Record the verify response (organization id, `checked`, `first_invalid_seq`, `reason`), time, and who ran it.
4. Notify the security owner and the data owner of the tenant per policy.

## 3. Triage `first_invalid_seq = S` (read-only, as owner role)
```sql
SELECT seq, id, actor_user_id, action, target_type, target_id, correlation_id, occurred_at, prev_hash, event_hash
FROM enterprise_audit_events WHERE organization_id = :org AND seq BETWEEN :S - 2 AND :S + 2 ORDER BY seq;
SELECT * FROM enterprise_audit_heads WHERE organization_id = :org;
SELECT count(*), max(seq) FROM enterprise_audit_events WHERE organization_id = :org;
```
- `head_mismatch` with `count == head.seq + k` or `count < head.seq`: tail truncation / missing events, or a backup restored without the matching head row.
- Gap in `seq` at S: a deleted row.
- Same `seq`, different hash: edited row. Compare with the most recent verified backup (restore it to a scratch database with `ha/dr-drill` procedures and diff the rows around `S`).
- Right after a restore, a failure usually means the restore was partial or mixed two backups: re-run the restore from one consistent dump.
- Check which database roles can write these tables and who connected around `occurred_at` of events near S (PostgreSQL logs, `pg_stat_activity` history if kept, role grants).

## 4. Recovery
Never "repair" hashes in place. Options after the investigation: restore the tables from the last verified backup into a scratch database, verify that chain, and decide with the security owner whether to replace the production rows (this loses events after the backup; the outbox and application logs can help to reconcile) or keep production data and document the broken range as a known-tampered segment. Any such action must itself be recorded outside the chain.

## 5. Verify and follow up
Re-run verify for the organization; the scheduled sweep re-checks all organizations and clears the gauges on its next pass (at most `AUDIT_VERIFY_INTERVAL_SECONDS`).

## 6. Key-boundary and external-anchor failures (V6-13, `docs/01-architecture/platform-architecture/AUDIT_ANCHORING_V6_13.md`)
New `reason` values in the verify result / `audit chain INVALID` log line, and what they mean:
- `key_regression`: an older key signs after a newer one (rows) or the head is sealed with an older key than the last row.
- `boundary_mismatch` / `boundary_beyond_head`: the recorded rotation boundary of key K (`enterprise_audit_key_boundaries`) does not match the chain: the tail was cut back and re-signed with a retired key (V6-13), or the head was rolled back. Treat as a key compromise: assume the retired key K_old is known to an attacker.
- `boundary_invalid`: a boundary row is edited (its MAC is made with its own key).
- `boundary_missing` (strict environments): a keyed key id has no boundary row; either a pre-0037 chain that was never backfilled (run `python -m app.audit_seal`, which verifies first and then writes the missing boundaries) or a deleted row (compare with anchors and a backup).
- `truncated_below_anchor` / `rewritten_below_anchor`: the database chain is shorter than, or has another hash at, the seq of a signed external anchor. This is proof of truncation/rewrite older than the last anchor, even if the chain and head verify and are correctly signed. `first_invalid_seq` = last good-looking seq + 1 (truncation) or the anchored seq (rewrite).
- `anchor_signature_invalid` / `anchor_invalid` / `anchor_unreadable` / `anchor_key_unavailable`: the anchor store itself is damaged or the anchoring keys are missing from `AUDIT_ANCHOR_KEY` / `AUDIT_ANCHOR_PREVIOUS_KEYS`. `anchor_unreadable` and `anchor_key_unavailable` count as unverifiable (warning), the others as invalid (page).
Actions: preserve the anchor directory (read-only copy) and the database snapshot (section 2); the anchors are the trusted side. Rotate BOTH the audit key and the anchoring key if the attacker may hold them, and do not delete anchors to "clear" an alert.

Anchoring job failures: alerts `AuroraAuditAnchorFailing` (`aurora_audit_anchor_failures_total{reason}` increased: `sink_error` = storage unreachable/full/read-only, `chain_invalid` = refused to anchor an invalid chain, `anchor_conflict` = same seq already anchored with another hash = rewrite, `config`, `db_error`) and `AuroraAuditAnchorStale` (`aurora_audit_anchor_last_success_timestamp_seconds` older than 2 h or missing, also when the job is disabled). The head is not anchored while any of these fire, so the window in which a keyed attacker can cut the tail without detection grows; fix the sink first.
