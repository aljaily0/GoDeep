from pathlib import Path


def test_password_reset_migration_is_chained_to_session_version_migration():
    migration_dir = Path(__file__).parents[1] / "alembic" / "versions"
    migration = (migration_dir / "0009_password_reset_tokens.py").read_text(encoding="utf-8")
    assert 'revision = "0009_password_reset_tokens"' in migration
    assert 'down_revision = "0008_user_token_version"' in migration
    assert 'sa.Column("token_hash", sa.String(length=64), primary_key=True)' in migration
    assert 'sa.Column("used_at", sa.DateTime(timezone=True), nullable=True)' in migration


def test_password_reset_endpoints_do_not_return_raw_token():
    source = (Path(__file__).parents[1] / "app" / "api.py").read_text(encoding="utf-8")
    request_handler = source.split('def request_password_reset', 1)[1].split('@app.post("/api/auth/password-reset/confirm")', 1)[0]
    assert '"token": raw_token' not in request_handler
    assert 'hashlib.sha256(raw_token.encode("utf-8")).hexdigest()' in request_handler
    assert '"إذا كان البريد مرتبطًا بحساب نشط' in request_handler
