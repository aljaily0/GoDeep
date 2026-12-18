"""OIDC single sign-on: `users.oidc_issuer` / `users.oidc_subject` (+ unique identity index) and two small pre-authentication
tables, `oidc_auth_requests` (state/nonce/PKCE verifier, single use) and `oidc_login_codes` (one-time hand-off code, hashed).

RLS: `users` is global (not tenant-scoped, no policy), and both new tables hold pre-authentication data that belongs to no
organization, so none of them gets a tenant policy (same as `password_reset_tokens`, `revoked_tokens`). Fresh databases get
everything from 0001 (create_all), so every step is guarded. Reversible.
"""
import sqlalchemy as sa
from alembic import op

revision = "0040_oidc_sso"
down_revision = "0039_membership_invitations"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    cols = {c["name"] for c in insp.get_columns("users")}
    if "oidc_issuer" not in cols:
        op.add_column("users", sa.Column("oidc_issuer", sa.String(512), nullable=True))
    if "oidc_subject" not in cols:
        op.add_column("users", sa.Column("oidc_subject", sa.String(255), nullable=True))
    if "uq_users_oidc_identity" not in {i["name"] for i in sa.inspect(bind).get_indexes("users")}:
        op.create_index("uq_users_oidc_identity", "users", ["oidc_issuer", "oidc_subject"], unique=True)
    if "oidc_auth_requests" not in tables:
        op.create_table(
            "oidc_auth_requests",
            sa.Column("state_hash", sa.String(64), primary_key=True),
            sa.Column("binding_hash", sa.String(64), nullable=False),
            sa.Column("nonce", sa.String(128), nullable=False),
            sa.Column("code_verifier", sa.String(128), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_oidc_auth_requests_expires_at", "oidc_auth_requests", ["expires_at"])
    if "oidc_login_codes" not in tables:
        op.create_table(
            "oidc_login_codes",
            sa.Column("code_hash", sa.String(64), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_oidc_login_codes_user_id", "oidc_login_codes", ["user_id"])
        op.create_index("ix_oidc_login_codes_expires_at", "oidc_login_codes", ["expires_at"])


def downgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    for t in ("oidc_login_codes", "oidc_auth_requests"):
        if t in tables:
            op.drop_table(t)
    insp = sa.inspect(bind)
    if "uq_users_oidc_identity" in {i["name"] for i in insp.get_indexes("users")}:
        op.drop_index("uq_users_oidc_identity", table_name="users")
    cols = {c["name"] for c in insp.get_columns("users")}
    for c in ("oidc_subject", "oidc_issuer"):
        if c in cols:
            op.drop_column("users", c)
