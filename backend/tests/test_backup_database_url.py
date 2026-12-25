"""backup_database._connection_env must hand libpq a URL it accepts (no SQLAlchemy "+driver" suffix) and keep the
password out of the URL (PGPASSWORD only). The conversion is exercised for real, not mocked."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backup_database as bd  # noqa: E402


@pytest.mark.parametrize("scheme", ["postgresql+psycopg", "postgresql+psycopg2", "postgresql+asyncpg", "postgresql"])
def test_driver_suffix_is_stripped_and_password_moved_to_env(scheme):
    url, env = bd._connection_env(f"{scheme}://aurora_backup:s3cr%40t@haproxy:5432/ai_business_os?sslmode=verify-full")
    assert url == "postgresql://aurora_backup@haproxy:5432/ai_business_os?sslmode=verify-full"
    assert "+" not in url.split("://")[0] and "s3cr" not in url
    assert env["PGPASSWORD"] == "s3cr@t"


def test_no_password_leaves_pgpassword_untouched(monkeypatch):
    monkeypatch.delenv("PGPASSWORD", raising=False)
    url, env = bd._connection_env("postgresql+psycopg://u@h/db")
    assert url == "postgresql://u@h/db" and "PGPASSWORD" not in env


def test_non_postgres_url_is_refused():
    with pytest.raises(ValueError):
        bd._connection_env("mysql+pymysql://u:p@h/db")


def test_backup_passes_the_converted_url_to_pg_dump(tmp_path, monkeypatch):
    """The real function builds the pg_dump command; only subprocess.run / which are replaced, not the conversion."""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw["env"]
        Path(cmd[cmd.index("--file") + 1]).write_bytes(b"dump")
        return type("R", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr(bd.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(bd.subprocess, "run", fake_run)
    bd.backup_database("postgresql+psycopg://aurora_backup:pw@haproxy:5432/db", tmp_path / "a.dump")
    assert seen["cmd"][seen["cmd"].index("--dbname") + 1] == "postgresql://aurora_backup@haproxy:5432/db"
    assert seen["env"]["PGPASSWORD"] == "pw"
