"""Deprecation signalling for the legacy ungoverned agent-run route (see docs/01-architecture/platform-architecture/LEGACY_AGENT_RUN_DEPRECATION.md).

POST /api/companies/{company_id}/agents/{agent_id}/run keeps working unchanged; every response it produces carries
``Deprecation`` (RFC 9745 structured-field date), ``Sunset`` (RFC 8594 HTTP-date) and a ``Link`` to the governed
successor. The sunset date is a PLACEHOLDER the owner may change here (one place)."""
from __future__ import annotations

import logging
import re

from starlette.requests import Request

from app.metrics import LEGACY_AGENT_RUN_CALLS

DEPRECATED_SINCE_UNIX = 1797552000                 # 2026-12-18T00:00:00Z
SUNSET_HTTP_DATE = "Thu, 18 Mar 2027 00:00:00 GMT"  # placeholder planned removal date (2027-03-18)
_PATH_RE = re.compile(r"^/api/companies/(\d+)/agents/\d+/run$")
_log = logging.getLogger("ai_business_os.legacy_deprecation")


def deprecation_headers(company_id: str | int) -> dict[str, str]:
    return {"Deprecation": f"@{DEPRECATED_SINCE_UNIX}", "Sunset": SUNSET_HTTP_DATE,
            "Link": f'</api/v1/organizations/{company_id}/agent-executions>; rel="successor-version"'}


def install_legacy_agent_run_deprecation(app) -> None:
    @app.middleware("http")
    async def _legacy_agent_run_deprecation(request: Request, call_next):
        response = await call_next(request)
        m = _PATH_RE.match(request.url.path) if request.method == "POST" else None
        if m:
            for k, v in deprecation_headers(m.group(1)).items():
                response.headers[k] = v
        return response


def record_legacy_agent_run_call(organization_id: int, user_id: int, agent_id: int) -> None:
    """One WARNING line + one counter increment per call. Ids only: no payload, goal or secrets."""
    LEGACY_AGENT_RUN_CALLS.inc()
    _log.warning("legacy agent run called", extra={"event": "legacy.agent_run.deprecated_call",
                 "organization_id": organization_id, "user_id": user_id, "agent_id": agent_id})
