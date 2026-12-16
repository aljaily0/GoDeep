"""Exactly one owner per company, enforced by the database (increment 10c, BC-4).

Pre-flight: the migration FAILS (no auto-fix) when any company has != 1 owner, listing the offending company ids; fix the
data by hand (assign/demote owners) and re-run. Then a partial unique index `uq_memberships_one_owner` on
`memberships(company_id) WHERE role = 'owner'` is created (PostgreSQL and SQLite). The index guarantees AT MOST one
owner; "at least one" remains an application invariant (owners cannot be demoted/removed/suspended). Reversible.
"""
import sqlalchemy as sa
from alembic import op

revision = "0036_memberships_one_owner"
down_revision = "0035_memberships_rls"
branch_labels = None
depends_on = None

INDEX = "uq_memberships_one_owner"


def upgrade():
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT c.id, COUNT(m.id) AS owners FROM companies c "
        "LEFT JOIN memberships m ON m.company_id = c.id AND m.role = 'owner' "
        "GROUP BY c.id HAVING COUNT(m.id) <> 1 ORDER BY c.id")).fetchall()
    if rows:
        listing = ", ".join(f"company_id={r[0]} (owners={r[1]})" for r in rows)
        raise RuntimeError(
            "Migration 0036 aborted: every company must have exactly one owner before the one-owner unique index "
            f"can be created. Offending companies: {listing}. Fix the data manually and re-run (no auto-fix).")
    if not _has_index(bind):   # fresh databases already get it from 0001 (create_all of the current models)
        op.create_index(INDEX, "memberships", ["company_id"], unique=True,
                        postgresql_where=sa.text("role = 'owner'"), sqlite_where=sa.text("role = 'owner'"))


def _has_index(bind):
    return any(i["name"] == INDEX for i in sa.inspect(bind).get_indexes("memberships"))


def downgrade():
    if _has_index(op.get_bind()):
        op.drop_index(INDEX, table_name="memberships")
