"""Outbox ordering by a database sequence and poison-event handling (increment 4, I3B-5).

`seq` (BIGINT, default nextval) replaces the per-process wall-clock `created_at` as the relay's primary order, so
cross-host clock skew cannot reorder events. `attempts`/`last_error`/`dead_lettered_at` let the relay dead-letter a
persistently failing event instead of blocking every tenant. Guarded: the legacy create_all() migrations may already
have created the columns (without the sequence default).
"""
from alembic import op

revision = "0028_outbox_sequence_deadletter"
down_revision = "0027_kernel_state_stores"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        # SQLite: plain columns (no sequence); relay falls back to (created_at, id)
        for ddl in ("ALTER TABLE outbox_events ADD COLUMN seq BIGINT",
                    "ALTER TABLE outbox_events ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE outbox_events ADD COLUMN dead_lettered_at TIMESTAMP",
                    "ALTER TABLE outbox_events ADD COLUMN last_error VARCHAR(200)"):
            try:
                op.execute(ddl)
            except Exception:
                pass
        return
    op.execute("ALTER TABLE outbox_events ADD COLUMN IF NOT EXISTS seq BIGINT")
    op.execute("ALTER TABLE outbox_events ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE outbox_events ADD COLUMN IF NOT EXISTS dead_lettered_at TIMESTAMPTZ")
    op.execute("ALTER TABLE outbox_events ADD COLUMN IF NOT EXISTS last_error VARCHAR(200)")
    op.execute("CREATE SEQUENCE IF NOT EXISTS outbox_events_seq_seq OWNED BY outbox_events.seq")
    # backfill existing rows in their historical (created_at, id) order, then continue after the maximum
    op.execute("UPDATE outbox_events o SET seq = s.rn FROM (SELECT id, row_number() OVER (ORDER BY created_at, id) AS rn "
               "FROM outbox_events WHERE seq IS NULL) s WHERE o.id = s.id")
    op.execute("SELECT setval('outbox_events_seq_seq', COALESCE((SELECT max(seq) FROM outbox_events), 0) + 1, false)")
    op.execute("ALTER TABLE outbox_events ALTER COLUMN seq SET DEFAULT nextval('outbox_events_seq_seq')")
    op.execute("ALTER TABLE outbox_events ALTER COLUMN seq SET NOT NULL")
    op.execute("CREATE INDEX IF NOT EXISTS ix_outbox_unpublished_seq ON outbox_events (seq) "
               "WHERE published_at IS NULL AND dead_lettered_at IS NULL")


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP INDEX IF EXISTS ix_outbox_unpublished_seq")
    for col in ("last_error", "dead_lettered_at", "attempts", "seq"):
        op.execute(f"ALTER TABLE outbox_events DROP COLUMN IF EXISTS {col}")
    op.execute("DROP SEQUENCE IF EXISTS outbox_events_seq_seq")
