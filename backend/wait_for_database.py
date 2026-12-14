"""Wait for the configured PostgreSQL endpoint before running migrations."""
import os
import sys
import time


def main() -> int:
    try:
        import psycopg
    except ImportError as exc:
        raise SystemExit("psycopg is required") from exc
    url = os.environ["DATABASE_URL"].replace(
        "postgresql+psycopg://", "postgresql://", 1
    )
    deadline = time.monotonic() + int(os.getenv("DB_WAIT_TIMEOUT_SECONDS", "180"))
    last_error = None
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(url, connect_timeout=5) as conn:
                conn.execute("SELECT 1")
            print("PostgreSQL endpoint is ready")
            return 0
        except Exception as exc:  # startup retries include failover windows
            last_error = exc
            time.sleep(2)
    print(f"PostgreSQL did not become ready: {last_error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
