"""Membership invitations (increment 10e): `membership_invitations` with FORCE RLS `tenant_isolation` (same predicate as 0035).

Only the SHA-256 of the token is stored (unique). At most ONE pending invitation per (company, e-mail) via a partial unique
index. RLS (PostgreSQL): rows visible/writable only for `app.current_org_id`; org UNSET = unrestricted (0024 convention), which
the accept route relies on: the invitee is not a member yet, so the row is looked up by token hash with the org unset and the
session is scoped to the invitation's company before any write. Fresh databases get the table from 0001 (create_all) so the
create is guarded. Reversible.
"""
import sqlalchemy as sa
from alembic import op

revision = "0039_membership_invitations"
down_revision = "0038_membership_status"
branch_labels = None
depends_on = None

TABLE = "membership_invitations"
_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"


def upgrade():
    bind = op.get_bind()
    if TABLE not in sa.inspect(bind).get_table_names():
        op.create_table(
            TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("email", sa.String(320), nullable=False),
            sa.Column("role", sa.String(30), nullable=False),
            sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("invited_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("accepted_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_membership_invitations_company_id", TABLE, ["company_id"])
        op.create_index("ix_membership_invitations_email", TABLE, ["email"])
        op.create_index("uq_membership_invitations_pending", TABLE, ["company_id", "email"], unique=True,
                        postgresql_where=sa.text("status = 'pending'"), sqlite_where=sa.text("status = 'pending'"))
    if bind.dialect.name != "postgresql":
        return
    pred = f"({_ORG} IS NULL OR company_id = {_ORG}::integer)"
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f"CREATE POLICY tenant_isolation ON {TABLE} USING {pred} WITH CHECK {pred}")


def downgrade():
    bind = op.get_bind()
    if TABLE not in sa.inspect(bind).get_table_names():
        return
    if bind.dialect.name == "postgresql":
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.drop_table(TABLE)
