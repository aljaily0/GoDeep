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
import os
import pathlib
import uuid
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from typing import Any

from .principals import Principal, is_agent_principal


class Provenance(StrEnum):
    USER = "user"                      # trusted
    SYSTEM = "system"                  # trusted
    TOOL_OUTPUT = "tool_output"        # untrusted
    RETRIEVED = "retrieved"            # untrusted (documents, search, RAG)
    EXTERNAL = "external"              # untrusted (web, email, third-party input)

    @property
    def trusted(self) -> bool:
        return self in (Provenance.USER, Provenance.SYSTEM)


@dataclass(frozen=True)
class Tainted:
    value: Any
    provenance: Provenance
    source: str = ""

    def __post_init__(self) -> None:
        # A label can never launder content: wrapping a value that already contains untrusted
        # Tainted leaves (nested, dict keys, dataclass/pydantic fields, deque, mappings...)
        # inherits the worst provenance (I2A-6). A trusted label over a value that has opaque
        # content we cannot inspect (custom objects, callables) is downgraded to EXTERNAL
        # (fail closed, I3A-2).
        if self.provenance.trusted:
            for leaf in _leaves(self.value):
                if isinstance(leaf, Tainted) and not leaf.trusted:
                    object.__setattr__(self, "provenance", leaf.provenance)
                    return
                if isinstance(leaf, _Opaque):
                    object.__setattr__(self, "provenance", Provenance.EXTERNAL)
                    return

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


# Known limitation (documented, I3A-2): ``user(unwrap(t))`` / ``user(str(t.value))`` /
# ``dataclasses.replace(t, provenance=USER)`` / ``object.__setattr__`` re-label data after the
# label has been stripped. Python cannot track provenance through plain strings. Only trusted
# runtime code (the gateway/pipeline), never agent code, should be allowed to call ``user()`` /
# ``system()``; hand agents ``ToolGateway.caller()`` and nothing else.


def unwrap(value: Any) -> Any:
    if isinstance(value, Tainted):
        return unwrap(value.value)
    if isinstance(value, dict):
        return {unwrap(k): unwrap(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unwrap(v) for v in value]
    if isinstance(value, tuple):
        return tuple(unwrap(v) for v in value)
    return value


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
            if name not in args or is_trusted(args[name]):
                continue
            plain = unwrap(args[name])
            allows = self._find(tool, name)
            permitted = any(a.allowed_values is None or
                            (isinstance(plain, str) and plain in a.allowed_values) for a in allows)
            if name in security_args:
                if not permitted:
                    out.append(f"untrusted value for security-relevant arg '{name}'"
                               + (" (not in allowed values)" if allows else ""))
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
