import pytest
from app.config import Settings, validate_production_settings


def production_settings(**overrides):
    values = dict(environment="production", jwt_secret="j" * 48,
                  bootstrap_token="b" * 48, cors_origins="https://app.example.com",
                  trusted_hosts="api.example.com,app.example.com",
                  public_base_url="https://app.example.com",
                  database_url="postgresql://user:pass@localhost/app",
                  audit_hmac_key="a" * 48)
    values.update(overrides)
    return Settings(**values)


def test_production_settings_accept_strong_secrets_and_server_database():
    validate_production_settings(production_settings())


@pytest.mark.parametrize("overrides", [
    {"jwt_secret": "unsafe-development-secret-change-me"},
    {"jwt_secret": "short"},
    {"bootstrap_token": "unsafe-bootstrap-token-change-me"},
    {"cors_origins": "*"},
    {"trusted_hosts": "*"},
    {"jwt_algorithm": "none"},
    {"public_base_url": "http://api.example.com"},
    {"bootstrap_token": "j" * 48},
    {"database_url": "sqlite:///./forbidden.db"},
])
def test_production_settings_reject_unsafe_configuration(overrides):
    with pytest.raises(RuntimeError):
        validate_production_settings(production_settings(**overrides))


def test_development_keeps_local_defaults_available():
    validate_production_settings(Settings(environment="development"))
