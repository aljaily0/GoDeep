# ADR-0002: Fail-closed verification
- Status: Accepted
- Decision: Deny promotion if evidence is missing, failed, incomplete, unsigned,
  or bound to a different artifact digest.
- Rationale: Missing evidence must never be interpreted as approval.
