"""AURORA Software Product Manufacturing Center: pure kernel logic (no database, no backend import; ADR-0008).

Modules:
  stations   - the 18 manufacturing stations (code, not data): inputs/outputs, phase, gates, AI role
  families   - product capability registry: what can honestly be designed / built / tested / scanned / deployed here
  workflow   - workflow templates as a validated DAG, readiness, bounded rework
  lifecycle  - product lifecycle and station-job state machines (single transition tables), station status derivation
  trace      - traceability graph: allowed links, orphans, requirement coverage

See docs/05-development/software-factory/FACTORY_DISCOVERY_AND_ARCHITECTURE.md.
"""
