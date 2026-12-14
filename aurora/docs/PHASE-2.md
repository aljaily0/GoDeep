# Phase 2 — Specialized Agent Catalog 0.2.0

Seventeen executable deterministic agents are registered through
`aurora.agent_factory.build_default_registry()`. They consume structured JSON
from `TaskSpec.constraints.payload` and return reports in
`AgentResult.metadata.report`.

Implemented roles: requirements, architecture, database, backend, frontend,
API engineering, infrastructure, integration, refactoring, testing, security,
code review, DevOps, reliability, performance, knowledge, and meta-agent.

Capability boundary: these agents perform deterministic analysis and plan
validation. They are not yet LLM-backed autonomous coding agents, security
vulnerability scanners, migration executors, durable knowledge services, or
deployment controllers. Development agents do not modify source files.
