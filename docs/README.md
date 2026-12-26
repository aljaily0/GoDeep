# AURORA documentation

All project documentation lives here (code-level package docs stay with their package, e.g. `aurora/docs/`,
`aurora/README.md`). Previous locations of every moved file: [`REORGANIZATION_MAP.md`](REORGANIZATION_MAP.md).
Release notes are in [`../releases/`](../releases/), one folder per version.

| Section | Contents |
|---|---|
| [`00-governance/decision-records/`](00-governance/decision-records/) | Architecture Decision Records ADR-0001 ... ADR-0010 (e.g. ADR-0008: `aurora/` never imports `backend/`) |
| [`01-architecture/enterprise-blueprint/`](01-architecture/enterprise-blueprint/) | Current-state assessment, gap analysis, target architecture, dependency graph, implementation plan, readiness matrix, test & security strategy |
| [`01-architecture/ai-architecture/`](01-architecture/ai-architecture/) | AI Gateway integration (Phase 2), Engineering Intelligence (Phase 3) - backend side; kernel side in `aurora/docs/` |
| [`01-architecture/data-architecture/`](01-architecture/data-architecture/) | Strict fail-closed RLS, task lifecycle persistence (Phase 1), PostgreSQL migration plan |
| [`01-architecture/platform-architecture/`](01-architecture/platform-architecture/) | OIDC SSO, audit anchoring, API counts/filters, legacy routes inventory and deprecation, UI design system |
| [`02-roadmap/foundation/`](02-roadmap/foundation/), [`02-roadmap/phases/`](02-roadmap/phases/) | Historical AURORA product phases 0.1.0 ... 1.0.0 and phases 11-13 (HA, security hardening, IAM). `phase-07` keeps both the root and the kernel-package variants (`*_KERNEL_AR.md`). |
| [`02-roadmap/increments/`](02-roadmap/increments/) | Enterprise-core and legacy-migration increments (backend, frontend) |
| [`02-roadmap/research/`](02-roadmap/research/) | Competitive landscape, literature review, research-to-roadmap |
| [`03-validation/phase-reports/`](03-validation/phase-reports/) | Validation report of each historical phase |
| [`03-validation/increment-reviews/`](03-validation/increment-reviews/), [`03-validation/audits/`](03-validation/audits/) | Independent verifier reviews of the increments, frontend audit |
| [`04-operations/`](04-operations/) | Production deployment, high availability + TLS, disaster recovery, observability (SLOs, telemetry), runbooks |
| [`05-development/`](05-development/) | Testing strategy and the test-evidence engine (`testing/`), frontend dependencies |

The AI Execution Foundation roadmap (Phase 0 discovery, Phase 1 task lifecycle, Phase 2 AI Gateway, Phase 3
Engineering Intelligence, ...) is a separate, current numbering: its documents are under `01-architecture/`
(`data-architecture/TASK_LIFECYCLE_PERSISTENCE.md`, `ai-architecture/`), not under `02-roadmap/phases/`.
