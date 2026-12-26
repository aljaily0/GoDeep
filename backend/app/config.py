from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    app_name: str = "AI Business OS"
    environment: str = "development"
    database_url: str = "postgresql+psycopg://aurora:CHANGE_ME@localhost:5432/ai_business_os"
    jwt_secret: str = "unsafe-development-secret-change-me"
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 15
    bootstrap_token: str = "unsafe-bootstrap-token-change-me"
    cors_origins: str = "http://localhost:3000"
    trusted_hosts: str = "*"
    openai_api_key: str = ""
    openai_model: str = ""
    openai_timeout_seconds: int = 25
    # AI Gateway (Phase 2, docs/01-architecture/ai-architecture/AI_GATEWAY_INTEGRATION.md). Providers are registered ONLY when listed here AND their
    # models are configured; an API key alone (OPENAI_API_KEY) never enables anything. OPENAI_MODEL is legacy/ignored.
    aurora_ai_providers: str = ""               # comma separated provider ids; "openai" is the only adapter today
    aurora_openai_models: str = ""              # JSON list of model descriptors (see docs/01-architecture/ai-architecture/AI_GATEWAY_INTEGRATION.md)
    aurora_openai_base_url: str = ""            # optional OpenAI-compatible endpoint (https, or loopback http)
    aurora_openai_organization: str = ""
    # AI Governance (docs/01-architecture/ai-architecture/AI_GOVERNANCE_API.md): hosted adapters (official endpoints only),
    # the local loopback model, the platform egress master switch (default OFF) and the local inference timeout.
    aurora_gemini_models: str = ""
    aurora_groq_models: str = ""
    aurora_openrouter_models: str = ""
    aurora_local_ai_models: str = ""
    aurora_local_ai_base_url: str = ""          # loopback OpenAI-compatible endpoint, e.g. http://127.0.0.1:11434/v1
    aurora_ai_external_egress_enabled: bool = False
    aurora_ai_local_timeout_seconds: int = 300  # 30..300 (the gateway rejects timeouts above 300 s)
    # Heavy local code generation only (purpose engineering_codegen): 30..600. Conservative default = the general local
    # timeout; raise it only with measured evidence for the model/hardware (see AI_GOVERNANCE_API.md, timeouts).
    aurora_ai_codegen_timeout_seconds: int = 300
    # Platform Operators: comma separated user ids allowed to change GLOBAL provider state. Empty = nobody (fail closed).
    aurora_platform_operator_user_ids: str = ""
    # Outbox relay: the events stream is trimmed to ~this many entries on every publish (approximate MAXLEN, never exact: cheap).
    # Bounds Redis memory; a consumer group must keep up within this window. 1_000..100_000_000, validated at startup.
    outbox_stream_maxlen: int = Field(default=1_000_000, ge=1_000, le=100_000_000)
    # Other provider keys: development convenience only (aurora_ai_env_secrets=true); production reads Vault.
    gemini_api_key: str = ""
    groq_api_key: str = ""
    openrouter_api_key: str = ""
    # Provider secrets: Vault KV v2 when vault_url is set (token from VAULT_TOKEN / vault_token). The environment
    # secret store (OPENAI_API_KEY) is a development convenience only: it needs aurora_ai_env_secrets=true and is
    # REJECTED by validate_production_settings.
    aurora_vault_url: str = ""
    aurora_vault_token: str = ""
    aurora_vault_mount: str = "secret"
    aurora_vault_namespace: str = ""
    aurora_ai_env_secrets: bool = False
    # Engineering Intelligence (Phase 3, docs/01-architecture/ai-architecture/ENGINEERING_INTELLIGENCE.md). Repository roots are ONLY registered by the
    # operator here: JSON {"<root_key>": {"path": "<absolute dir>", "organizations": [<organization ids>]}}. A tenant can
    # use a root only when its id is listed; a user-supplied path is never trusted. Read-only access.
    aurora_repo_roots: str = "{}"
    aurora_engineering_agent: str = "0"         # "1" registers + activates the engineering agent manifest; "0" = refuse
    aurora_engineering_approval_ttl_seconds: int = 86400   # 300..604800
    # Governed engineering EXECUTION (Phase 4+5, docs/01-architecture/ai-architecture/ENGINEERING_EXECUTION.md). Disabled by default:
    # Docker is not a complete isolation boundary, so production activation needs an explicit operator decision.
    aurora_engineering_executor: str = "0"      # "1" enables the code generation + sandbox executor
    aurora_engineering_workspace_root: str = ""  # existing directory for isolated checkouts; never inside a repository root
    aurora_engineering_docker: str = "docker"   # docker CLI used for the sandbox
    aurora_workflow_history_key: str = ""       # HMAC key of the durable workflow history chain (required in production)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from_email: str = ""
    smtp_use_tls: bool = True
    public_base_url: str = "http://localhost:3000"
    mfa_encryption_key: str = ""
    # Legacy /api/companies/{id}/agents/{id}/run executes agents OUTSIDE the governed kernel. None = on outside
    # production, off in production; set explicitly to override. Every use is audited.
    allow_legacy_agent_run: bool | None = None
    # Keyed audit chain (increment 6). The key must live OUTSIDE the database. Never logged.
    audit_hmac_key: str = ""
    audit_hmac_key_id: str = "k1"
    audit_hmac_previous_keys: str = ""        # "id1:key1,id2:key2": retired keys, verification only
    # V6-01: when true, a head that is not sealed (no keyed head MAC) fails verification ("head_unsealed").
    # None = on in strict environments (everything except test/development/dev/local), off otherwise.
    audit_require_sealed_heads: bool | None = None
    # /metrics bearer token (V6-16). Empty = endpoint open (network-level restriction, the default); set it to require
    # "Authorization: Bearer <token>" (Prometheus: authorization.credentials / credentials_file).
    metrics_bearer_token: str = ""
    # Periodic jobs in distributed_worker.py; 0 = off.
    audit_verify_interval_seconds: int = 0
    # External anchoring of audit heads (V6-13 follow-up). 0 = off; required (> 0) in strict environments.
    audit_anchor_interval_seconds: int = 0
    audit_anchor_dir: str = ""                  # write-once file sink root (object-store mount / separate volume)
    audit_anchor_key: str = ""                  # signs anchors; SEPARATE from AUDIT_HMAC_KEY; never logged
    audit_anchor_key_id: str = "a1"
    audit_anchor_previous_keys: str = ""        # "id1:key1,...": retired anchoring keys, verification only
    audit_anchor_webhook_url: str = ""          # optional publish-only HTTP adapter; empty = disabled
    audit_anchor_webhook_timeout_seconds: int = 5
    # V6-13: when true every keyed key id in a chain must have a signed rotation boundary row. None = strict envs.
    audit_require_key_boundaries: bool | None = None
    rls_recheck_interval_seconds: int = 0
    # Generic OpenID Connect single sign-on (see docs/01-architecture/platform-architecture/OIDC_SSO.md). Disabled unless issuer + client id + redirect URI are set.
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""                # confidential client; empty = public client (PKCE S256 is always used)
    oidc_redirect_uri: str = ""                 # the backend callback, e.g. https://api.example.com/api/auth/oidc/callback
    oidc_scopes: str = "openid email profile"
    oidc_allowed_email_domains: str = ""        # comma separated; empty = any verified e-mail of an existing user
    oidc_auto_provision: bool = False           # create users for unknown verified e-mails (never grants a membership)
    oidc_clock_skew_seconds: int = 60
    oidc_http_timeout_seconds: float = 5.0
    oidc_cache_ttl_seconds: int = 3600          # discovery + JWKS cache, clamped to 60..86400
    oidc_display_name: str = ""                 # label shown on the sign-in button (non-secret)
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()


def integrity_job_problems(config: Settings = settings) -> list[str]:
    """V6-03: in strict environments the worker must run both periodic integrity jobs (interval > 0)."""
    from app.enterprise_core import is_strict_environment
    if not is_strict_environment(config.environment):
        return []
    out = []
    if config.audit_verify_interval_seconds <= 0:
        out.append("AUDIT_VERIFY_INTERVAL_SECONDS must be > 0")
    if config.rls_recheck_interval_seconds <= 0:
        out.append("RLS_RECHECK_INTERVAL_SECONDS must be > 0")
    return out


def audit_anchor_problems(config: Settings = settings) -> list[str]:
    """External anchoring configuration check (worker start). Strict environments REQUIRE anchoring (interval > 0, a
    file sink to read anchors back, a strong anchoring key distinct from the other secrets, https webhook); elsewhere
    only an enabled interval is checked for consistency. Messages never contain key material."""
    from app.audit_keys import AuditKeyConfigError, MIN_KEY_CHARS_PRODUCTION, build_keyring
    from app.enterprise_core import is_strict_environment
    strict = is_strict_environment(config.environment)
    interval = config.audit_anchor_interval_seconds
    if not strict and interval <= 0:
        return []
    out = []
    if interval <= 0:
        out.append("AUDIT_ANCHOR_INTERVAL_SECONDS must be > 0")
    if strict and not config.audit_anchor_dir:
        out.append("AUDIT_ANCHOR_DIR is required (anchors must be readable for verification)")
    if not config.audit_anchor_dir and not config.audit_anchor_webhook_url:
        out.append("an anchor sink (AUDIT_ANCHOR_DIR or AUDIT_ANCHOR_WEBHOOK_URL) is required")
    if not config.audit_anchor_key:
        out.append("AUDIT_ANCHOR_KEY is required")
    else:
        try:
            ring = build_keyring(config.audit_anchor_key, config.audit_anchor_key_id, config.audit_anchor_previous_keys)
        except AuditKeyConfigError as exc:
            out.append(str(exc).replace("AUDIT_HMAC_", "AUDIT_ANCHOR_"))
        else:
            if strict and any(len(k) < MIN_KEY_CHARS_PRODUCTION for k in ring.keys.values()):
                out.append(f"anchoring keys must be at least {MIN_KEY_CHARS_PRODUCTION} characters")
        if config.audit_anchor_key in {config.audit_hmac_key, config.jwt_secret, config.bootstrap_token}:
            out.append("AUDIT_ANCHOR_KEY must differ from AUDIT_HMAC_KEY, JWT_SECRET and BOOTSTRAP_TOKEN")
    url = config.audit_anchor_webhook_url
    if url and not url.lower().startswith(("https://", "http://")):
        out.append("AUDIT_ANCHOR_WEBHOOK_URL must be an http(s) URL")
    elif url and strict and not url.lower().startswith("https://"):
        out.append("AUDIT_ANCHOR_WEBHOOK_URL must use https outside development/test")
    return out


def ai_gateway_config_problems(config: Settings = settings) -> list[str]:
    """AI gateway configuration check (all environments). Messages never contain keys or tokens."""
    out: list[str] = []
    ids = [p.strip().lower() for p in config.aurora_ai_providers.split(",") if p.strip()]
    known = {"openai", "gemini", "groq", "openrouter", "local"}
    for pid in ids:
        if pid not in known:
            out.append(f"AURORA_AI_PROVIDERS: unknown provider {pid!r}")
    from app.ai_gateway_service import parse_model_descriptors, ModelConfigError
    model_vars = {"openai": ("AURORA_OPENAI_MODELS", config.aurora_openai_models),
                  "gemini": ("AURORA_GEMINI_MODELS", config.aurora_gemini_models),
                  "groq": ("AURORA_GROQ_MODELS", config.aurora_groq_models),
                  "openrouter": ("AURORA_OPENROUTER_MODELS", config.aurora_openrouter_models),
                  "local": ("AURORA_LOCAL_AI_MODELS", config.aurora_local_ai_models)}
    for pid, (var, raw) in model_vars.items():
        if pid not in ids:
            continue
        if not raw.strip():
            out.append(f"{var} is required when the {pid} provider is enabled")
            continue
        try:
            parse_model_descriptors(pid, raw.strip(), location="local" if pid == "local" else "external")
        except ModelConfigError as exc:
            out.append(f"{var}: {exc}")
    if "openai" in ids:
        url = config.aurora_openai_base_url.strip().lower()
        if url:
            from urllib.parse import urlsplit
            parts = urlsplit(url)
            loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
            if not parts.hostname or not (parts.scheme == "https" or (parts.scheme == "http" and loopback)):
                out.append("AURORA_OPENAI_BASE_URL must use https (plain http is allowed only for a loopback host)")
    local_url = config.aurora_local_ai_base_url.strip()
    if "local" in ids or local_url:
        from aurora.ai_gateway.providers.local_adapter import validate_loopback_url
        try:
            validate_loopback_url(local_url)
        except ValueError as exc:
            out.append(f"AURORA_LOCAL_AI_BASE_URL: {exc}")
    if not 30 <= int(config.aurora_ai_local_timeout_seconds) <= 300:
        out.append("AURORA_AI_LOCAL_TIMEOUT_SECONDS must be between 30 and 300")
    if not 30 <= int(config.aurora_ai_codegen_timeout_seconds) <= 600:
        out.append("AURORA_AI_CODEGEN_TIMEOUT_SECONDS must be between 30 and 600")
    raw_ops = [x.strip() for x in config.aurora_platform_operator_user_ids.split(",") if x.strip()]
    if any(not (x.isascii() and x.isdigit()) or int(x) <= 0 for x in raw_ops):
        out.append("AURORA_PLATFORM_OPERATOR_USER_IDS must be a comma separated list of positive user ids")
    if config.aurora_ai_env_secrets and config.environment.lower() in {"production", "prod"}:
        out.append("AURORA_AI_ENV_SECRETS (environment secret store) is not allowed in production; use Vault")
    if any(p != "local" for p in ids) and config.environment.lower() in {"production", "prod"} and not config.aurora_vault_url.strip():
        out.append("Production requires AURORA_VAULT_URL to read provider API keys when a provider is enabled")
    return out


def engineering_config_problems(config: Settings = settings) -> list[str]:
    """Engineering Intelligence configuration check. Messages never contain absolute paths or keys."""
    out: list[str] = []
    if config.aurora_engineering_agent.strip() not in {"0", "1"}:
        out.append("AURORA_ENGINEERING_AGENT must be 0 or 1")
    if not 300 <= config.aurora_engineering_approval_ttl_seconds <= 604800:
        out.append("AURORA_ENGINEERING_APPROVAL_TTL_SECONDS must be between 300 and 604800")
    if str(getattr(config, "aurora_engineering_executor", "0")).strip() not in {"0", "1"}:
        out.append("AURORA_ENGINEERING_EXECUTOR must be 0 or 1")
    elif str(getattr(config, "aurora_engineering_executor", "0")).strip() == "1":
        out.extend(engineering_executor_config_problems(config))
    prod = config.environment.lower() in {"production", "prod"}
    if prod:
        from app.engineering_repos import parse_roots
        out.extend(parse_roots(config.aurora_repo_roots)[1])
        if (config.aurora_engineering_agent.strip() == "1" or str(getattr(config, "aurora_engineering_executor", "0")).strip() == "1") \
                and len(config.aurora_workflow_history_key) < 32:
            out.append("AURORA_WORKFLOW_HISTORY_KEY (at least 32 characters) is required in production when the "
                       "engineering agent or executor is enabled")
    return out


def engineering_executor_config_problems(config: Settings = settings) -> list[str]:
    """Checks that only apply while AURORA_ENGINEERING_EXECUTOR=1. Messages never contain absolute paths."""
    from pathlib import Path
    out: list[str] = []
    if not config.aurora_engineering_docker.strip():
        out.append("AURORA_ENGINEERING_DOCKER must name the docker CLI")
    raw = config.aurora_engineering_workspace_root.strip()
    if not raw:
        return out + ["AURORA_ENGINEERING_WORKSPACE_ROOT is required when the executor is enabled"]
    try:
        ws = Path(raw).resolve(strict=True)
    except (OSError, RuntimeError):
        return out + ["AURORA_ENGINEERING_WORKSPACE_ROOT must be an existing directory"]
    if not ws.is_dir():
        return out + ["AURORA_ENGINEERING_WORKSPACE_ROOT must be an existing directory"]
    from app.engineering_repos import parse_roots
    for spec in parse_roots(config.aurora_repo_roots)[0].values():
        try:
            root = Path(spec.path).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if ws == root or ws.is_relative_to(root) or root.is_relative_to(ws):
            out.append("AURORA_ENGINEERING_WORKSPACE_ROOT must be disjoint from every repository root")
            break
    return out


def oidc_enabled(config: Settings = settings) -> bool:
    return bool(config.oidc_issuer.strip() and config.oidc_client_id.strip() and config.oidc_redirect_uri.strip())


def oidc_config_problems(config: Settings = settings) -> list[str]:
    """OIDC configuration check. Nothing is checked while OIDC is unconfigured. Messages never contain secrets."""
    if not (config.oidc_issuer.strip() or config.oidc_client_id.strip() or config.oidc_client_secret):
        return []
    out = []
    if not oidc_enabled(config):
        out.append("OIDC_ISSUER, OIDC_CLIENT_ID and OIDC_REDIRECT_URI must all be set together")
    prod = config.environment.lower() in {"production", "prod"}
    for name, value in (("OIDC_ISSUER", config.oidc_issuer), ("OIDC_REDIRECT_URI", config.oidc_redirect_uri)):
        v = value.strip().lower()
        if not v:
            continue
        if not v.startswith(("https://", "http://")):
            out.append(f"{name} must be an http(s) URL")
        elif prod and not v.startswith("https://"):
            out.append(f"Production {name} must use HTTPS")
    if config.oidc_issuer.strip() and ("#" in config.oidc_issuer or "?" in config.oidc_issuer):
        out.append("OIDC_ISSUER must not contain a query or fragment")
    if config.oidc_clock_skew_seconds < 0 or config.oidc_clock_skew_seconds > 300:
        out.append("OIDC_CLOCK_SKEW_SECONDS must be between 0 and 300")
    if config.oidc_http_timeout_seconds <= 0 or config.oidc_http_timeout_seconds > 30:
        out.append("OIDC_HTTP_TIMEOUT_SECONDS must be between 0 and 30")
    return out


def validate_production_settings(config: Settings = settings) -> None:
    """Fail closed when production secrets or deployment settings are unsafe."""
    from app.database_url import normalize_database_url, UnsupportedDatabaseURL
    try:
        normalize_database_url(config.database_url)
    except UnsupportedDatabaseURL as exc:
        raise RuntimeError("All environments require PostgreSQL via DATABASE_URL") from exc
    oidc_problems = oidc_config_problems(config)
    if oidc_problems:
        raise RuntimeError("Invalid OIDC configuration: " + "; ".join(oidc_problems))
    ai_problems = ai_gateway_config_problems(config)
    if ai_problems:
        raise RuntimeError("Invalid AI gateway configuration: " + "; ".join(ai_problems))
    eng_problems = engineering_config_problems(config)
    if eng_problems:
        raise RuntimeError("Invalid engineering configuration: " + "; ".join(eng_problems))
    if config.environment.lower() not in {"production", "prod"}:
        return
    defaults = {"unsafe-development-secret-change-me", "unsafe-bootstrap-token-change-me", "replace-with-a-long-random-secret", "replace-with-a-separate-random-token-at-least-32-chars"}
    if config.jwt_secret in defaults or len(config.jwt_secret) < 32:
        raise RuntimeError("Production requires a unique JWT_SECRET of at least 32 characters")
    if config.bootstrap_token in defaults or len(config.bootstrap_token) < 32:
        raise RuntimeError("Production requires a unique BOOTSTRAP_TOKEN of at least 32 characters")
    origins = [origin.strip() for origin in config.cors_origins.split(",") if origin.strip()]
    if not origins or "*" in origins:
        raise RuntimeError("Production CORS_ORIGINS must be explicit and must not contain '*'")
    hosts = [host.strip() for host in config.trusted_hosts.split(",") if host.strip()]
    if not hosts or "*" in hosts:
        raise RuntimeError("Production TRUSTED_HOSTS must be explicit and must not contain '*'")
    if config.jwt_algorithm not in {"HS256", "HS384", "HS512"}:
        raise RuntimeError("Production JWT_ALGORITHM must use an approved HMAC algorithm")
    if config.jwt_secret == config.bootstrap_token:
        raise RuntimeError("JWT_SECRET and BOOTSTRAP_TOKEN must be different secrets")
    if config.public_base_url.lower().startswith("http://"):
        raise RuntimeError("Production PUBLIC_BASE_URL must use HTTPS")
    from app.audit_keys import AuditKeyConfigError, MIN_KEY_CHARS_PRODUCTION, build_keyring
    if not config.audit_hmac_key:
        raise RuntimeError("Production requires AUDIT_HMAC_KEY (keyed audit-chain hash)")
    if len(config.audit_hmac_key) < MIN_KEY_CHARS_PRODUCTION:
        raise RuntimeError(f"Production AUDIT_HMAC_KEY must be at least {MIN_KEY_CHARS_PRODUCTION} characters")
    if config.audit_hmac_key in {config.jwt_secret, config.bootstrap_token}:
        raise RuntimeError("AUDIT_HMAC_KEY must not reuse JWT_SECRET or BOOTSTRAP_TOKEN")
    try:
        ring = build_keyring(config.audit_hmac_key, config.audit_hmac_key_id, config.audit_hmac_previous_keys)
    except AuditKeyConfigError as exc:
        raise RuntimeError(str(exc)) from None      # message carries no key material
    if any(len(k) < MIN_KEY_CHARS_PRODUCTION for k in ring.keys.values()):
        raise RuntimeError(f"Production audit keys (AUDIT_HMAC_PREVIOUS_KEYS) must be at least "
                           f"{MIN_KEY_CHARS_PRODUCTION} characters")
