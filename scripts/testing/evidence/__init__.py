"""AURORA Incremental Verification & Test Evidence Engine (stdlib only).

Trust model in one paragraph: evidence is *content addressed*.  A stored PASS is
reused only if every input that could change the outcome (test file bytes,
transitive source dependencies, config, environment, dependency lockfiles, the
command we would run now) hashes to exactly what was recorded.  Anything the
engine cannot compute or verify yields UNKNOWN/INVALIDATED, never VALID.
Git commit SHAs are informational only.  Imported evidence is never trusted
without a verified HMAC.  Records are data: they are never executed.
"""
