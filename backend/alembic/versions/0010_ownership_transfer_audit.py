"""Ownership transfer is represented by existing membership roles; no schema change."""
revision = "0010_ownership_transfer_audit"
down_revision = "0009_password_reset_tokens"
branch_labels = None
depends_on = None

def upgrade():
    # No database schema changes required; ownership is stored in memberships.role.
    pass

def downgrade():
    pass
