"""Phase 1 hard fail-closed containment for external model (OpenAI) calls.

No setting, environment variable or API key can enable external model execution
in Phase 1. The Phase 2 AI Gateway replaces this module with an explicitly
authorised, audited and governed integration path.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class ExternalAIDisabled(RuntimeError):
    """Raised when code insists on an external model call that is contained."""


def external_ai_permitted(purpose: str) -> bool:
    """Always False in Phase 1, regardless of OPENAI_API_KEY/OPENAI_MODEL or any setting."""
    return False


def log_blocked(purpose: str) -> None:
    """Log that an external AI call was blocked. Purpose only: never keys or prompt content."""
    logger.info("external AI call blocked by Phase 1 containment (purpose=%s)", str(purpose)[:80])
