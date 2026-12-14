from app.auth_rate_limit import LoginRateLimiter


def test_rate_limiter_blocks_after_configured_failures():
    limiter = LoginRateLimiter(max_attempts=3, window_seconds=60)
    keys = ["ip:127.0.0.1", limiter.account_key("person@example.com")]
    for timestamp in (1.0, 2.0, 3.0):
        limiter.record_failure(keys, now=timestamp)
    assert limiter.retry_after(keys, now=3.0) == 58


def test_rate_limiter_expires_attempts_and_can_clear_after_success():
    limiter = LoginRateLimiter(max_attempts=2, window_seconds=10)
    keys = ["ip:127.0.0.1", limiter.account_key("person@example.com")]
    limiter.record_failure(keys, now=1.0)
    limiter.record_failure(keys, now=2.0)
    assert limiter.retry_after(keys, now=12.1) == 0
    limiter.record_failure(keys, now=13.0)
    limiter.clear(keys)
    assert limiter.retry_after(keys, now=13.0) == 0
