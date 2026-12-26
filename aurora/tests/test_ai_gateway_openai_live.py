"""Controlled real-provider test. SKIPPED unless explicitly enabled in an approved environment:
  AURORA_IT_OPENAI=1  and  AURORA_IT_OPENAI_KEY_FILE=<path to a file containing only the key>
Optional: AURORA_IT_OPENAI_MODEL (default gpt-4o-mini). The key is read from the file and never printed."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

_KEY_FILE = os.environ.get("AURORA_IT_OPENAI_KEY_FILE", "")
pytestmark = pytest.mark.skipif(
    os.environ.get("AURORA_IT_OPENAI") != "1" or not _KEY_FILE or not Path(_KEY_FILE).is_file(),
    reason="live OpenAI test disabled (set AURORA_IT_OPENAI=1 and AURORA_IT_OPENAI_KEY_FILE)")


class _Key:
    def __init__(self, v: str) -> None:
        self._v = v

    def reveal(self) -> str:
        return self._v

    def __repr__(self) -> str:
        return "Key(***)"


def test_live_minimal_completion_and_stream():
    from aurora.ai_gateway.contracts import CAP_STREAMING, CAP_TEXT, CancelToken, Message, ModelDescriptor, ProviderCall
    from aurora.ai_gateway.providers.openai_adapter import OpenAIAdapter

    model = os.environ.get("AURORA_IT_OPENAI_MODEL", "gpt-4o-mini")
    key = _Key(Path(_KEY_FILE).read_text(encoding="utf-8").strip())
    a = OpenAIAdapter([ModelDescriptor("openai", model, None, "external", frozenset({CAP_TEXT, CAP_STREAMING}),
                                       None, 256)])
    c = ProviderCall("live-1", model, (Message("user", "Reply with the single word: pong"),), 32, 30.0,
                     correlation_id="aurora-live-1")
    r = a.generate(c, api_key=key, cancel=CancelToken())
    assert r.text and r.provider_request_id and r.usage.total_tokens
    chunks = list(a.stream(c, api_key=key, cancel=CancelToken()))
    assert chunks[-1].done and chunks[-1].usage is not None
