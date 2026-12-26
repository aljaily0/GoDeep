"""Hardening round: (1) one-time confirmation is consumed atomically and BEFORE transmission, also under real concurrency;
(2) a Platform Operator's global provider disable/enable is honoured by every OTHER worker from the durable table, never from a
stale per-process registry.

SQLite tests use the in-memory `gv` fixture (one shared connection: no real concurrency, so concurrency tests are PostgreSQL only and
their names contain 'postgres'). NO network: providers are the recording fakes of test_ai_governance. Synthetic data only.
"""
import json
import os
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from aurora.ai_gateway.contracts import GatewayDenied, Principal
from aurora.ai_gateway.egress import OutboundPublicQuery, build_public_request
from aurora.ai_gateway.health import ProviderHealthRegistry

from app import ai_gateway_service as svc
from app import ai_governance_api as gov
from app.config import settings
from app.models import AIPublicQueryConfirmation, EnterpriseAuditEvent
from tests.test_ai_governance import (GOOD_QUERY, PQ, gv, generic, prepare, pq, ready)  # noqa: F401
from tests.test_ai_provider_controls import (confirm, no_calls, operators, plat, rows,  # noqa: F401
                                             _clean_global_state)
from tests.test_enterprise_core import env  # noqa: F401  (fixture used by gv)
from tests.test_legacy_software_rls_increment7 import sw  # noqa: F401  (fixture used by gv)

BACKEND = Path(__file__).resolve().parents[1]


def _is_pg(g) -> bool:
    db = g.Session()
    try:
        return db.get_bind().dialect.name == "postgresql"
    finally:
        db.close()


# ============================================================================================ point 1: atomic consumption
def test_the_confirmation_is_consumed_and_committed_strictly_before_transmission(gv):
    """Event log of the engine: the consuming UPDATE, then a COMMIT, then the provider call. Never transmit-then-consume."""
    ready(gv)
    p = prepare(gv, generic()).json()
    bind = gv.Session().get_bind()
    log: list[str] = []

    def on_sql(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE AI_PUBLIC_QUERY_CONFIRMATIONS") and "used_at" in statement:
            log.append("consume" if "confirmed" in repr(params) else "other_update")

    def on_commit(conn):
        log.append("commit")

    event.listen(bind, "before_cursor_execute", on_sql)
    event.listen(bind, "commit", on_commit)
    orig = gv.ext._go

    def spy(call, api_key):
        log.append("transmit")
        return orig(call, api_key)

    gv.ext._go = spy
    try:
        assert confirm(gv, p).status_code == 200
    finally:
        event.remove(bind, "before_cursor_execute", on_sql)
        event.remove(bind, "commit", on_commit)
    assert log.count("transmit") == 1 and log.count("consume") == 1
    i_consume, i_transmit = log.index("consume"), log.index("transmit")
    assert i_consume < i_transmit and "commit" in log[i_consume:i_transmit], log      # committed before anything leaves


def test_a_burnt_or_expired_confirmation_can_never_be_revived(gv):
    ready(gv)
    p = prepare(gv, generic()).json()
    db = gv.Session()
    c = db.get(AIPublicQueryConfirmation, p["confirmation_id"])
    c.expires_at = c.expires_at - timedelta(seconds=gov.CONFIRMATION_TTL_SECONDS + 5)
    db.commit()
    db.close()
    first = confirm(gv, p)
    assert first.status_code == 403 and first.json()["reasons"] == ["confirmation_expired"]
    again = confirm(gv, p)                                           # burnt by the expired attempt: a retry says "used"
    assert again.status_code == 403 and again.json()["reasons"] == ["confirmation_already_used"]
    assert rows(gv, AIPublicQueryConfirmation)[0].outcome == "invalidated:confirmation_expired"
    # a used confirmation stays used even if its row would still be inside the TTL window
    p2 = prepare(gv, generic()).json()
    assert p2["confirmation_id"] != p["confirmation_id"] and confirm(gv, p2).status_code == 200
    replay = [confirm(gv, p2) for _ in range(3)]
    assert all(r.status_code == 403 and r.json()["reasons"] == ["confirmation_already_used"] for r in replay)
    assert len(gv.ext.calls) == 1


def test_the_consuming_update_is_conditional_so_a_lost_race_never_transmits(gv):
    """Deterministic stand-in for the race: the row is consumed by 'another worker' between the confirm's read and its UPDATE
    (simulated with a second statement right before the UPDATE). The loser must see rowcount 0 and transmit nothing."""
    ready(gv)
    p = prepare(gv, generic()).json()
    bind = gv.Session().get_bind()
    fired = []

    def steal(conn, cursor, statement, params, context, executemany):
        if not fired and statement.lstrip().upper().startswith("UPDATE AI_PUBLIC_QUERY_CONFIRMATIONS") and "confirmed" in repr(params):
            fired.append(1)
            cursor.execute("UPDATE ai_public_query_confirmations SET used_at = CURRENT_TIMESTAMP, outcome = 'confirmed'")

    event.listen(bind, "before_cursor_execute", steal)
    try:
        r = confirm(gv, p)
    finally:
        event.remove(bind, "before_cursor_execute", steal)
    assert fired and r.status_code == 403 and r.json()["reasons"] == ["confirmation_already_used"]
    no_calls(gv)


def _barrier_confirms(g, prep, n):
    """n workers confirm ONE prepared query, all released together; every worker is a separate request => separate DB session."""
    results = []
    barrier = threading.Barrier(n)
    lock = threading.Lock()

    def worker():
        barrier.wait(timeout=60)
        r = confirm(g, prep)
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=180)
    assert not any(t.is_alive() for t in threads)
    return results


def test_postgres_concurrent_confirms_transmit_exactly_once(gv):
    if not _is_pg(gv):
        pytest.skip("real concurrency needs separate PostgreSQL connections")
    ready(gv)
    n, k = 8, 3
    preps = [prepare(gv, generic(f"{GOOD_QUERY} Round {i}")).json() for i in range(k)]
    seen = []
    orig = gv.ext._go

    def spy(call, api_key):                                  # at transmit time ANOTHER connection must already see it consumed
        db = gv.Session()
        try:
            for c in db.execute(select(AIPublicQueryConfirmation.used_at, AIPublicQueryConfirmation.outcome)
                                .where(AIPublicQueryConfirmation.query_sha256 == gov._sha(call.messages[-1].content))):
                seen.append((c.used_at is not None, c.outcome))
        finally:
            db.close()
        return orig(call, api_key)

    gv.ext._go = spy
    results = []
    for prep in preps:                        # rounds are sequential (pool / rate-limit bound); each round is n-way concurrent
        gov.reset_rate_limits()
        results.append(_barrier_confirms(gv, prep, n))
    for res in results:
        codes = sorted(r.status_code for r in res)
        assert codes == [200] + [403] * (n - 1), [r.text[:200] for r in res]
        assert all(r.json()["reasons"] == ["confirmation_already_used"] for r in res if r.status_code == 403)
    assert len(gv.ext.calls) == k and gv.loc.calls == []                 # exactly ONE transmission per confirmation
    assert seen == [(True, "confirmed")] * k                              # consumed + committed before the provider was called
    stored = rows(gv, AIPublicQueryConfirmation)
    assert len(stored) == k and all(c.used_at is not None and c.outcome == "transmitted" for c in stored)
    db = gv.Session()
    actions = [e.action for e in db.query(EnterpriseAuditEvent).filter_by(organization_id=gv.ids["a"])]
    db.close()
    assert actions.count("ai.public_query.confirmed") == k and actions.count("ai.public_query.transmitted") == k
    assert actions.count("ai.public_query.confirmation_rejected") == k * (n - 1)


def test_postgres_concurrent_confirms_with_a_tampered_binding_never_transmit(gv):
    """Concurrent mix: half the workers send the exact binding, half a changed query. At most one (valid) transmission, and
    a changed-query attempt never consumes a transmission for itself."""
    if not _is_pg(gv):
        pytest.skip("real concurrency needs separate PostgreSQL connections")
    ready(gv)
    p = prepare(gv, generic()).json()
    out, lock = [], threading.Lock()
    barrier = threading.Barrier(8)

    def worker(i):
        barrier.wait(timeout=60)
        r = confirm(gv, p, query=p["outbound_query"] + " x") if i % 2 else confirm(gv, p)
        with lock:
            out.append((i % 2, r.status_code))

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join(timeout=180) for t in ts]
    assert all(code == 403 for odd, code in out if odd)                  # a changed query is never sent
    assert sum(1 for odd, code in out if not odd and code == 200) <= 1 and len(gv.ext.calls) <= 1
    for c in gv.ext.calls:
        assert c.messages[-1].content == p["outbound_query"]


# =========================================================================================== point 2: global disable, workers
class _Worker:
    """Another worker process, simulated in-process: its own EMPTY health registry and its own DB session / gateway."""

    def __init__(self, g, monkeypatch, state="AVAILABLE"):
        self.g, self.mp = g, monkeypatch
        self.registry = ProviderHealthRegistry()

    def __enter__(self):
        self._saved = svc._HEALTH
        svc._HEALTH = self.registry
        return self

    def __exit__(self, *exc):
        svc._HEALTH = self._saved

    def request(self, tenant="a"):
        org = str(self.g.ids[tenant])
        return build_public_request(Principal("user", "1", org), org, OutboundPublicQuery("official_docs", GOOD_QUERY))

    def gateway(self):
        db = self.g.Session()
        return db, svc.build_gateway(db)


def test_another_worker_with_a_stale_available_registry_refuses_the_very_next_request(gv, monkeypatch):
    ready(gv)
    operators(gv, "manager_a")
    w = _Worker(gv, monkeypatch)
    with w:
        assert w.registry.state("gemini").state.value == "AVAILABLE"
        db, gw = w.gateway()
        assert gw.plan_destination(w.request())[0] == "gemini"                      # worker B routes to it ...
        db.close()
    assert plat(gv, "manager_a", "disable").status_code == 200                        # ... operator disables on worker A
    with w:
        assert w.registry.state("gemini").state.value == "AVAILABLE"                  # B was NOT told: still stale
        db2, gw2 = w.gateway()                                                        # B's next request (new gateway, same registry)
        with pytest.raises(GatewayDenied):
            gw2.plan_destination(w.request())
        with pytest.raises(GatewayDenied):
            gw2.infer(w.request())
        with pytest.raises(GatewayDenied):
            gw2.stream(w.request())                                                   # streaming is never allowed either
        assert gv.ext.calls == []
        assert w.registry.state("gemini").state.value == "DISABLED"                   # converged to the durable state
        db2.close()
    # the same through HTTP on a worker that never heard of the disable, for prepare AND confirm
    with _Worker(gv, monkeypatch):
        r = prepare(gv, generic())
        assert r.status_code == 403 and "confirmation_id" not in r.text
        assert rows(gv, AIPublicQueryConfirmation) == []
    no_calls(gv)


def test_a_confirmation_prepared_before_the_global_disable_cannot_transmit_afterwards(gv, monkeypatch):
    ready(gv)
    operators(gv, "manager_a")
    p = prepare(gv, generic()).json()
    assert plat(gv, "manager_a", "disable").status_code == 200
    with _Worker(gv, monkeypatch):                                                    # confirm lands on a stale worker
        r = confirm(gv, p)
    assert r.status_code == 403 and r.json()["code"] in ("egress_denied", "ai_not_authorized")
    no_calls(gv)
    assert plat(gv, "manager_a", "enable", reason="resolved").status_code == 200
    assert confirm(gv, p).status_code == 403 and len(gv.ext.calls) == 0               # the burnt confirmation is not revived


def test_a_local_disabled_cache_is_cleared_by_another_workers_enable(gv, monkeypatch):
    """Worker B handled the DISABLE (its registry says DISABLED); worker A handles the ENABLE. B must not stay blocked forever:
    its next request reads the durable table (enabled) and converges its registry back."""
    ready(gv)
    operators(gv, "manager_a")
    with _Worker(gv, monkeypatch) as b:
        assert plat(gv, "manager_a", "disable").status_code == 200                    # B applies it locally
        assert b.registry.state("gemini").state.value == "DISABLED"
    with _Worker(gv, monkeypatch) as a:
        assert plat(gv, "manager_a", "enable", reason="resolved").status_code == 200  # A applies the enable
    assert b.registry.state("gemini").state.value == "DISABLED"                       # B's local cache is stale (fail-safe)
    with b:
        assert pq(gv, generic()).status_code == 200 and len(gv.ext.calls) == 1        # ... and is cleared by its next request
        assert b.registry.state("gemini").state.value == "AVAILABLE"
        listing = gv.client.get(f"/api/v1/organizations/{gv.ids['a']}/ai-providers", headers=gv.h["owner_a"])
        assert listing.status_code == 200


def test_an_unreadable_global_or_tenant_control_table_blocks_dispatch_on_every_path(gv, monkeypatch):
    ready(gv)
    for attr in ("AIProviderGlobalControl", "AIProviderTenantControl"):
        with monkeypatch.context() as m:
            m.setattr(svc, attr, None)                                                # any read error
            with _Worker(gv, monkeypatch) as w:
                db, gw = w.gateway()
                with pytest.raises(GatewayDenied):
                    gw.plan_destination(w.request())
                with pytest.raises(GatewayDenied):
                    gw.infer(w.request())
                db.close()
            assert prepare(gv, generic()).status_code == 403
    no_calls(gv)
    assert prepare(gv, generic()).status_code == 200                                  # state restored: routing works again


def test_the_listing_reports_the_durable_global_state_not_a_stale_local_one(gv):
    ready(gv)
    svc.get_health_registry().disable("gemini")                                       # stale local DISABLED, nothing durable
    db = gv.Session()
    try:
        assert gov.provider_states(db, gv.ids["a"], "gemini")["global_state"] == "enabled"
    finally:
        db.close()                                                                  # an open transaction would block PG teardown


def test_a_global_disable_blocks_an_already_running_pinned_confirm_on_the_gateway_path(gv, monkeypatch):
    """Direct gateway.infer under a pin (what confirm does) on a worker with a stale registry: still denied."""
    ready(gv)
    operators(gv, "manager_a")
    assert plat(gv, "manager_a", "disable").status_code == 200
    with _Worker(gv, monkeypatch) as w:
        db, gw = w.gateway()
        with svc.pinned_destination("gemini", "gemini-model"), pytest.raises(GatewayDenied):
            gw.infer(w.request())
        db.close()
    no_calls(gv)


# ================================================================================ point 2: separate OS process (PostgreSQL)
_WORKER_SCRIPT = r"""
import json, os, sys
from types import SimpleNamespace
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from aurora.ai_gateway.contracts import GatewayDenied, Principal
from aurora.ai_gateway.egress import OutboundPublicQuery, build_public_request
from aurora.trust_deploy import InMemorySecretStore
from app import ai_gateway_service as svc
from app.config import settings
from tests.test_ai_governance import FakeAdapter, KEY, GOOD_QUERY

settings.aurora_ai_external_egress_enabled = True
ext, loc = FakeAdapter("gemini", "external"), FakeAdapter("local", "local", max_out=256)
store = InMemorySecretStore({"ai/providers/gemini/api_key": KEY}, {"service:ai-gateway": ("ai/providers/",)})
kernel = SimpleNamespace(stores=None, _gateways={}, memory_tenant_kill_active=lambda org: False)
Session = sessionmaker(bind=create_engine(os.environ["AURORA_HARDENING_DB_URL"]), autoflush=False, expire_on_commit=False)
org = sys.argv[1]
print(json.dumps({"ready": True, "registry": svc.get_health_registry().state("gemini").state.value}), flush=True)
for line in sys.stdin:
    cmd = line.strip()
    if cmd == "quit":
        break
    db = Session()
    try:
        gw = svc.build_gateway(db, providers={"gemini": ext, "local": loc}, secret_store=store, kernel_provider=lambda: kernel)
        req = build_public_request(Principal("user", "1", org), org, OutboundPublicQuery("official_docs", GOOD_QUERY))
        out = {}
        try:
            out["planned"] = gw.plan_destination(req)[0]
            if cmd == "infer":
                gw.infer(req)
            out["decision"] = "allowed"
        except GatewayDenied as d:
            out["decision"] = "denied:" + d.code
        out["registry"] = svc.get_health_registry().state("gemini").state.value      # AFTER the attempt
        out["calls"] = len(ext.calls)
    finally:
        db.close()
    print(json.dumps(out), flush=True)
"""


def test_postgres_a_separate_os_process_worker_honours_the_global_disable_and_enable(gv, monkeypatch):
    if not _is_pg(gv):
        pytest.skip("a separate OS process needs a shared PostgreSQL database")
    ready(gv)
    operators(gv, "manager_a")
    url = gv.Session().get_bind().url.render_as_string(hide_password=False)
    env = {**os.environ, "AURORA_HARDENING_DB_URL": url, "DATABASE_URL": url, "PYTHONPATH": os.pathsep.join(
        [str(BACKEND), str(BACKEND.parent / "aurora")]), "ENVIRONMENT": "test", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.path[:0] = sys.argv.pop(1).split(';'); exec(sys.argv.pop(1))",
                             f"{BACKEND};{BACKEND.parent / 'aurora'}", _WORKER_SCRIPT, str(gv.ids["a"])],
                            cwd=str(BACKEND), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8")
    killer = threading.Timer(240, proc.kill)
    killer.start()

    def read():
        while True:                                          # the app may log JSON lines on stdout: only our replies count
            line = proc.stdout.readline()
            assert line, proc.stderr.read()[-2000:]
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and ("ready" in obj or "registry" in obj):
                return obj

    def ask(cmd):
        proc.stdin.write(cmd + "\n")
        proc.stdin.flush()
        return read()

    try:
        assert read() == {"ready": True, "registry": "AVAILABLE"}
        assert ask("plan") == {"planned": "gemini", "decision": "allowed", "registry": "AVAILABLE", "calls": 0}
        assert plat(gv, "manager_a", "disable").status_code == 200                    # the worker process is not told
        off = ask("infer")
        assert off["decision"].startswith("denied:") and off["calls"] == 0 and "planned" not in off
        assert off["registry"] == "DISABLED"                                          # converged from the table, not pushed
        assert ask("plan")["decision"].startswith("denied:")
        assert plat(gv, "manager_a", "enable", reason="resolved").status_code == 200
        on = ask("infer")                                                             # its local DISABLED was stale: honoured enable
        assert on["decision"] == "allowed" and on["calls"] == 1 and on["registry"] == "AVAILABLE"
        proc.stdin.write("quit\n")
        proc.stdin.flush()
        proc.wait(timeout=60)
    finally:
        killer.cancel()
        if proc.poll() is None:
            proc.kill()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass
