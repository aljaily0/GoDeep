"""Provenance / taint labels (CaMeL-inspired, simplified). See docs for what this does NOT do.

Integrity only: values carry a label saying whether a trusted principal (user/system
instruction) or untrusted content (tool output, retrieved docs, external input) produced
them. Untrusted values may flow as *data*, but may not choose the tool or set
security-relevant arguments unless an explicit, attributed allowance exists.
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import decimal
import hashlib
import os
import pathlib
import sys
import threading
import unicodedata
import uuid
from collections import OrderedDict, deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from typing import Any

from .principals import Principal, is_agent_principal


class TaintError(TypeError):
    """Implicit conversion of a ``Tainted`` value to plain text/bytes was attempted. Use the
    audited ``declassify(value, reason, allowance)`` (or keep the value labelled)."""


class Provenance(StrEnum):
    USER = "user"                      # trusted
    SYSTEM = "system"                  # trusted
    TOOL_OUTPUT = "tool_output"        # untrusted
    RETRIEVED = "retrieved"            # untrusted (documents, search, RAG)
    EXTERNAL = "external"              # untrusted (web, email, third-party input)

    @property
    def trusted(self) -> bool:
        return self in (Provenance.USER, Provenance.SYSTEM)


def _raw(t: "Tainted") -> Any:
    """Unaudited internal read of the wrapped value (gateway/policy plumbing only)."""
    return object.__getattribute__(t, "value")


@dataclass(frozen=True, eq=False)
class Tainted:
    """A value with a provenance label.

    Increment 4 hardening (pure Python, best effort; see docs/AGENT_PLATFORM_INCREMENT_4.md):
      * ``str()``, ``format()``/f-strings, ``%``, ``bytes()`` raise ``TaintError`` - no silent
        conversion of untrusted content to an untainted string. ``repr()`` is redacted.
      * Reading ``.value`` of an UNTRUSTED label is recorded as a fingerprint of the strings
        inside (see ``matches_laundered``), so wrapping that string again with a trusted label
        (``user(t.value)``, ``dataclasses.replace(t, provenance=USER)``) is downgraded to
        EXTERNAL and ``TaintPolicy`` refuses it for security-relevant arguments.
      * ``declassify(value, reason, allowance)`` is the audited way out.
    """
    value: Any
    provenance: Provenance
    source: str = ""

    def __getattribute__(self, name: str) -> Any:
        v = object.__getattribute__(self, name)
        if name == "value":
            _note_access(self)
        return v

    def __post_init__(self) -> None:
        # A label can never launder content: wrapping a value that already contains untrusted
        # Tainted leaves (nested, dict keys, dataclass/pydantic fields, deque, mappings...)
        # inherits the worst provenance (I2A-6). A trusted label over a value that has opaque
        # content we cannot inspect (custom objects, callables) is downgraded to EXTERNAL
        # (fail closed, I3A-2). A trusted label over a string that was previously extracted
        # from an untrusted value is downgraded too (I4 taint hardening; heuristic).
        if self.provenance.trusted:
            raw = _raw(self)
            for leaf in _leaves(raw):
                if isinstance(leaf, Tainted) and not leaf.trusted:
                    object.__setattr__(self, "provenance", leaf.provenance)
                    return
                if isinstance(leaf, _Opaque):
                    object.__setattr__(self, "provenance", Provenance.EXTERNAL)
                    return
            if matches_laundered(raw):
                object.__setattr__(self, "provenance", Provenance.EXTERNAL)

    # --- no implicit laundering through text/bytes conversion -------------
    def __str__(self) -> str:
        raise TaintError("implicit str() of a Tainted value is refused; "
                         "use declassify(value, reason, allowance)")

    def __format__(self, spec: str) -> str:
        raise TaintError("formatting a Tainted value is refused; "
                         "use declassify(value, reason, allowance)")

    def __bytes__(self) -> bytes:
        raise TaintError("bytes() of a Tainted value is refused; "
                         "use declassify(value, reason, allowance)")

    def __repr__(self) -> str:
        return (f"Tainted(<redacted>, provenance={self.provenance.value!r}, "
                f"source={self.source!r})")

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Tainted):
            return NotImplemented
        return (_raw(self), self.provenance, self.source) == (
            _raw(other), other.provenance, other.source)

    def __hash__(self) -> int:
        return hash((_raw(self), self.provenance, self.source))

    @property
    def trusted(self) -> bool:
        return self.provenance.trusted


def user(value: Any) -> Tainted:
    return Tainted(value, Provenance.USER, "user")


def system(value: Any) -> Tainted:
    return Tainted(value, Provenance.SYSTEM, "system")


def untrusted(value: Any, provenance: Provenance = Provenance.EXTERNAL, source: str = "") -> Tainted:
    if provenance.trusted:
        raise ValueError("untrusted() needs an untrusted provenance")
    return Tainted(value, provenance, source)


def derive(value: Any, *inputs: Any) -> Tainted:
    """Value computed from ``inputs``: untrusted if any input is untrusted or unlabelled."""
    if inputs and all(is_trusted(i) for i in inputs):
        return Tainted(value, Provenance.SYSTEM, "derived")
    worst = next((leaf.provenance for i in inputs for leaf in _leaves(i)
                  if isinstance(leaf, Tainted) and not leaf.trusted), Provenance.EXTERNAL)
    return Tainted(value, worst, "derived")


class _Opaque:
    """Marker leaf for a value of a type we do not know how to inspect (never trusted)."""
    __slots__ = ("type_name",)

    def __init__(self, value: Any) -> None:
        self.type_name = type(value).__name__


_PRIMITIVES = (str, bytes, int, float, bool, type(None), complex, Enum, pathlib.PurePath,
               _dt.date, _dt.time, _dt.timedelta, decimal.Decimal, uuid.UUID)


def _leaves(value: Any, _depth: int = 0):
    """Yield every leaf. Unknown object types yield an ``_Opaque`` marker (=> untrusted)."""
    if _depth > 50:
        yield _Opaque(value)
    elif isinstance(value, Tainted):
        yield value
    elif isinstance(value, _PRIMITIVES):
        yield value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            yield from _leaves(k, _depth + 1)       # keys are data too
            yield from _leaves(v, _depth + 1)
    elif isinstance(value, (list, tuple, set, frozenset, deque)):
        for v in value:
            yield from _leaves(v, _depth + 1)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for f in dataclasses.fields(value):
            yield from _leaves(getattr(value, f.name, None), _depth + 1)
    elif hasattr(value, "model_fields") and hasattr(value, "model_dump"):   # pydantic model
        for name in type(value).model_fields:
            yield from _leaves(getattr(value, name, None), _depth + 1)
    else:
        yield _Opaque(value)


def is_trusted(value: Any) -> bool:
    """True only if there is at least one leaf and every leaf is an explicitly trusted label.
    Unlabelled => not trusted; an empty container carries no label => not trusted (no
    vacuous truth)."""
    leaves = list(_leaves(value))
    return bool(leaves) and all(isinstance(leaf, Tainted) and leaf.trusted for leaf in leaves)


# Residual (documented, I3A-2 / I4): Python cannot track provenance through plain strings.
# Closed in increment 4: str()/format()/bytes() of Tainted raise; ``.value`` / ``unwrap`` /
# ``declassify`` of untrusted content fingerprint the extracted strings so that an EXACT
# (normalised, >= 6 chars) re-label with ``user()`` / ``system()`` / ``replace(...)`` is
# downgraded. NOT closed: ``object.__getattribute__(t, "value")``, ``vars``/``dataclasses.asdict``/
# ``copy``/``pickle`` of a Tainted, modified strings (slicing, case changes, translation),
# ``object.__setattr__``. Only trusted runtime code, never agent code, may call ``user()`` /
# ``system()``; hand agents ``ToolGateway.caller()`` and nothing else.

_FP_MIN_LEN = 6
_FP_CAP = 8192
_fp_lock = threading.Lock()
_fp: "OrderedDict[str, None]" = OrderedDict()


def _fingerprint(s: str) -> str | None:
    norm = " ".join(unicodedata.normalize("NFKC", s).casefold().split())
    if len(norm) < _FP_MIN_LEN:
        return None
    return hashlib.sha256(norm.encode("utf-8", "replace")).hexdigest()


def _plain_strings(value: Any, _depth: int = 0):
    """Every str (bytes decoded leniently) inside ``value``, looking through Tainted."""
    if _depth > 50:
        return
    for leaf in _leaves(value):
        if isinstance(leaf, Tainted):
            yield from _plain_strings(_raw(leaf), _depth + 1)
        elif isinstance(leaf, str):
            yield leaf
        elif isinstance(leaf, (bytes, bytearray)):
            yield bytes(leaf).decode("utf-8", "replace")


def _register(value: Any) -> None:
    n = 0
    for s in _plain_strings(value):
        n += 1
        if n > 10000:
            break
        fp = _fingerprint(s)
        if fp is not None:
            with _fp_lock:
                _fp[fp] = None
                _fp.move_to_end(fp)
                while len(_fp) > _FP_CAP:
                    _fp.popitem(last=False)


def matches_laundered(value: Any) -> bool:
    """True if any string inside ``value`` equals (normalised) a string previously extracted
    from an UNTRUSTED ``Tainted`` via ``.value`` / ``unwrap`` / ``declassify``. Heuristic."""
    if not _fp:
        return False
    for s in _plain_strings(value):
        fp = _fingerprint(s)
        if fp is not None:
            with _fp_lock:
                if fp in _fp:
                    return True
    return False


def _note_access(t: "Tainted") -> None:
    if not object.__getattribute__(t, "provenance").trusted:
        _register(_raw(t))


def _clear_laundered() -> None:      # tests only
    with _fp_lock:
        _fp.clear()


# --- audited declassification ---------------------------------------------
DECLASSIFY_TOOL = "taint.declassify"


@dataclass(frozen=True)
class DeclassificationRecord:
    kind: str                 # "declassify" | "unwrap"
    reason: str
    granted_by: str
    provenance: str           # worst untrusted provenance seen
    source: str
    purpose: str | None
    at: _dt.datetime
    caller: str               # "file:line" of the call site (best effort)


_audit: "deque[DeclassificationRecord]" = deque(maxlen=1000)
_hook: Any = None


def declassification_log() -> tuple[DeclassificationRecord, ...]:
    return tuple(_audit)


def set_declassification_hook(hook: Any) -> None:
    """Optional ``hook(record)`` for durable audit. If it raises, the declassification fails."""
    global _hook
    _hook = hook


def declassify_allowance(granted_by: str, reason: str, purpose: str | None = None) -> Allowance:
    return Allowance(tool=DECLASSIFY_TOOL, arg=purpose, granted_by=granted_by, reason=reason)


def _untrusted_leaves(value: Any) -> list["Tainted"]:
    out: list[Tainted] = []

    def walk(v: Any, depth: int = 0) -> None:
        for leaf in _leaves(v):
            if isinstance(leaf, Tainted):
                if not leaf.trusted:
                    out.append(leaf)
                if depth < 50:
                    walk(_raw(leaf), depth + 1)
    walk(value)
    return out


def _record(kind: str, value: Any, reason: str, granted_by: str, purpose: str | None,
            track: bool = True) -> None:
    bad = _untrusted_leaves(value)
    if not bad:
        return
    try:
        f = sys._getframe(2)
        caller = f"{os.path.basename(f.f_code.co_filename)}:{f.f_lineno}"
    except Exception:
        caller = "?"
    rec = DeclassificationRecord(kind, reason, granted_by, bad[0].provenance.value,
                                 bad[0].source, purpose, _dt.datetime.now(_dt.timezone.utc),
                                 caller)
    if _hook is not None:
        _hook(rec)                       # a failing audit sink denies the declassification
    _audit.append(rec)
    if track:
        _register(value)


def _strip(value: Any) -> Any:
    if isinstance(value, Tainted):
        return _strip(_raw(value))
    if isinstance(value, dict):
        return {_strip(k): _strip(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_strip(v) for v in value)
    return value


def declassify(value: Any, reason: str, allowance: "Allowance", *, track: bool = True) -> Any:
    """Audited removal of labels. Requires a non-empty ``reason`` and an ``Allowance`` made by
    ``declassify_allowance`` (granted by a non-agent principal). Records a
    ``DeclassificationRecord`` for untrusted content. The returned plain value is remembered
    (fingerprint) so a later trusted re-label of the same string is downgraded, unless
    ``track=False``: for trusted runtime code that deliberately consumes a deterministic tool
    result and may legitimately pass it on as trusted (still audited, not fingerprinted)."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("declassify needs a reason")
    if not isinstance(allowance, Allowance) or allowance.tool != DECLASSIFY_TOOL:
        raise PermissionError("declassify needs a declassify Allowance")
    _record("declassify", value, reason, str(allowance.granted_by), allowance.arg, track)
    return _strip(value)


def unwrap(value: Any, *, reason: str | None = None) -> Any:
    """Strip labels (kept for compatibility). Unlike ``declassify`` it needs no Allowance, but
    stripping UNTRUSTED content is recorded (``declassification_log``) and fingerprinted."""
    _record("unwrap", value, reason or "", "", None)
    return _strip(value)


@dataclass(frozen=True)
class Allowance:
    """Explicit policy exception, attributed to a human/system principal."""
    tool: str
    arg: str | None            # None => untrusted data may select this tool
    granted_by: str
    reason: str
    allowed_values: frozenset[str] | None = None   # if set, value must be in this set

    def __post_init__(self) -> None:
        if (not isinstance(self.granted_by, (str, Principal)) or not str(self.granted_by).strip()
                or is_agent_principal(self.granted_by) or not self.reason):
            raise ValueError("allowance needs a non-agent principal and a reason")


@dataclass
class TaintPolicy:
    allowances: list[Allowance] = field(default_factory=list)

    def allow(self, a: Allowance) -> None:
        self.allowances.append(a)

    def _find(self, tool: str, arg: str | None) -> list[Allowance]:
        return [a for a in self.allowances if a.tool == tool and a.arg == arg]

    def check(self, tool: str, security_args: tuple[str, ...], path_args: tuple[str, ...],
              selected_by: Provenance | None, args: dict[str, Any],
              sandbox_root: str | None) -> list[str]:
        """Return violation strings (empty => allowed)."""
        out: list[str] = []
        if (selected_by is None or not selected_by.trusted) and not self._find(tool, None):
            out.append(f"tool '{tool}' selected by "
                       f"{'unlabelled' if selected_by is None else selected_by.value} input")
        for name in sorted(set(security_args) | set(path_args)):
            if name not in args:
                continue
            laundered = matches_laundered(args[name])
            if is_trusted(args[name]) and not laundered:
                continue
            plain = _strip(args[name])
            allows = self._find(tool, name)
            permitted = any(a.allowed_values is None or
                            (isinstance(plain, str) and plain in a.allowed_values) for a in allows)
            if name in security_args:
                if not permitted:
                    out.append(f"untrusted value for security-relevant arg '{name}'"
                               + (" (not in allowed values)" if allows else "")
                               + (" (matches declassified untrusted content)" if laundered
                                  else ""))
            elif not permitted and not _inside(plain, sandbox_root):
                out.append(f"untrusted path arg '{name}' outside sandbox")
        return out

def _inside(path: Any, root: str | None) -> bool:
    if not isinstance(path, str) or not root:
        return False
    base = os.path.realpath(root)
    target = os.path.realpath(path if os.path.isabs(path) else os.path.join(base, path))
    try:
        return os.path.commonpath([base, target]) == base
    except ValueError:  # different drives
        return False
