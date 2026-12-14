"""Principal classification (agent vs non-agent), robust to spoofed spellings.

Principals may be strings (legacy) or typed ``Principal`` objects minted by the backend identity layer; this is the
single shared check (registry, approve_result, AgentResult) so spoofing needs a real identity.
Normalisation: NFKD (accents become dropped Mn marks), drop invisible/format chars, strip, casefold. A principal is an agent if
its kind is ``agent`` (``agent:x``, ``Agent:x``, `` agent:x``, fullwidth forms...) or it equals
the id of any known agent. Anything non-string or empty is treated as an agent (fail closed).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Literal

# Invisible/zero-width characters evade comparison: format/control (Cf, Cc), combining marks (Mn, Me: e.g. U+034F
# grapheme joiner, variation selectors) and blank letters/symbols (Lo/So: Hangul fillers, Braille blank).
_INVISIBLE_CATEGORIES = ("Cf", "Cc", "Mn", "Me")
_INVISIBLE_CHARS = frozenset("\u115f\u1160\u3164\uffa0\u2800\u17b4\u17b5\ufffc")
# Confusables skeleton (small built-in table, no dependency): Cyrillic/Greek/Latin-extended
# look-alikes of ASCII letters and colon look-alikes. Applied after NFKD + casefold. Not a full
# UTS#39 table: for admin/approver identities use the typed ``Principal`` (ASCII-only ids).
_CONFUSABLES = {}
for _src, _dst in {
    "a": "\u0430\u03b1\u1d00\u0251", "b": "\u0432\u044c\u0299\u1d03", "c": "\u0441\u03f2\u1d04",
    "d": "\u0501\u1d05", "e": "\u0435\u03b5\u1d07\u04bd", "g": "\u0261\u0262",
    "h": "\u04bb\u029c", "i": "\u0456\u03b9\u0131\u026a\u04cf", "j": "\u0458\u1d0a",
    "k": "\u03ba\u1d0b", "l": "\u04c0\u029f\u217c", "m": "\u043c\u1d0d", "n": "\u0578\u0274",
    "o": "\u043e\u03bf\u1d0f\u0585", "p": "\u0440\u03c1\u1d18", "q": "\u051b",
    "r": "\u0433\u0280", "s": "\u0455\ua731", "t": "\u0442\u03c4\u1d1b", "u": "\u03c5\u1d1c\u057d",
    "v": "\u03bd\u1d20\u0475", "w": "\u051d\u1d21", "x": "\u0445\u03c7", "y": "\u0443\u03b3\u028f",
    "z": "\u1d22", ":": "\u2236\u0589\ua789\u02d0\u16ec\u205a\u0703\u0704\u05c3\u1361",
}.items():
    for _c in _dst:
        _CONFUSABLES[ord(_c)] = _src
_AGENT_PREFIX = re.compile(r"^agent(?![a-z0-9])")
PrincipalKind = Literal["user", "agent", "service"]
_KINDS = ("user", "agent", "service")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@\-]{0,199}")   # used with fullmatch (no trailing \n)


@dataclass(frozen=True, slots=True)
class Principal:
    """Typed, immutable identity. Only an authenticating layer (the backend) should mint one;
    string principals stay supported (``str(p)`` is ``kind:id``) so existing checks keep working.
    The ``kind`` is never inferred from the id: ``Principal('user', 'agent:x', ...)`` is rejected."""
    kind: PrincipalKind
    id: str
    tenant_id: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _KINDS:
            raise ValueError(f"invalid principal kind: {self.kind!r}")
        if not isinstance(self.id, str) or not _ID.fullmatch(self.id):
            raise ValueError("invalid principal id")
        if self.tenant_id is not None and (
                not isinstance(self.tenant_id, str) or not self.tenant_id
                or self.tenant_id != self.tenant_id.strip() or not self.tenant_id.isprintable()):
            raise ValueError("invalid principal tenant_id")

    def __str__(self) -> str:
        return f"{self.kind}:{self.id}"

    @property
    def is_agent(self) -> bool:
        return self.kind == "agent"


def normalize_principal(value: "str | Principal") -> str:
    if isinstance(value, Principal):
        value = str(value)
    s = unicodedata.normalize("NFKD", value)  # decomposes accents into Mn marks, which are then dropped
    s = "".join(c for c in s if (unicodedata.category(c) not in _INVISIBLE_CATEGORIES or c.isspace())
                and c not in _INVISIBLE_CHARS)
    s = s.casefold().translate(_CONFUSABLES)
    kind, sep, rest = s.partition(":")
    return (kind.strip() + sep + rest.strip()) if sep else s.strip()


def is_agent_principal(actor: object, agent_ids: Iterable[str] = ()) -> bool:
    if isinstance(actor, Principal):
        return actor.kind == "agent" or normalize_principal(actor.id) in {
            normalize_principal(i) for i in agent_ids}
    if not isinstance(actor, str):
        return True
    n = normalize_principal(actor)
    if not n:
        return True
    if _AGENT_PREFIX.match(n):     # "agent" followed by any separator (":", "/", "|", "-", " ")
        return True
    return n in {normalize_principal(i) for i in agent_ids}
