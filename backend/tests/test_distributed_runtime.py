import pytest
from app.resilience import CircuitBreaker

def test_circuit_breaker_opens_after_threshold_and_resets_on_success():
    breaker = CircuitBreaker(failure_threshold=2, reset_timeout=0.01)
    def fail():
        raise ValueError("downstream unavailable")
    with pytest.raises(ValueError):
        breaker.call(fail)
    with pytest.raises(ValueError):
        breaker.call(fail)
    assert breaker.state == "open"
    with pytest.raises(RuntimeError, match="circuit_open"):
        breaker.call(lambda: "ok")
    import time
    time.sleep(0.02)
    assert breaker.state == "half_open"
    assert breaker.call(lambda: "ok") == "ok"
    assert breaker.state == "closed"

def test_circuit_breaker_validates_configuration():
    with pytest.raises(ValueError):
        CircuitBreaker(failure_threshold=0)
