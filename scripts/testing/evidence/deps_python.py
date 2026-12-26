"""Static Python dependency analysis (stdlib ``ast``): transitive closure of repo-local imports.

Resolution mimics pytest's ``prepend`` import mode: modules are searched in the profile's
``python_roots`` plus the importing file's own directory (so bare sibling imports in test dirs
work).  Imports that resolve to nothing inside the repo are external (covered by the installed-
distribution fingerprint, not by this graph).

Fail-closed: any use of an import-machinery name (import_module/__import__/reload/find_spec/runpy.* ...,
including aliases such as ``from importlib import import_module as im`` and ``getattr(m, "import_module")``)
that is not a direct call with a string-literal target, any bare exec/eval/compile, and unparsable files
mark the closure *uncertain* (reasons list); callers must then yield UNKNOWN.  Literal targets resolve
like ordinary imports even through an alias.
Known blind spot (documented): non-Python data files read at runtime are only tracked through the
manifest's explicit ``extra_dependency_globs``.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

LOADERS = {"import_module", "__import__", "reload", "find_spec", "run_module", "run_path", "spec_from_file_location",
           "load_source", "module_from_spec", "exec_module", "load_module", "import_from_path"}
EXEC = {"exec", "eval", "compile"}
LITERAL_OK = {"import_module", "__import__"}  # the only loaders whose literal target we resolve statically
MODULES = {"importlib", "runpy", "imp", "pkgutil"}


def _root(node):
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


class PyGraph:
    def __init__(self, root: Path, roots):
        self.root = Path(root)
        self.roots = [r.strip("/") for r in roots]
        self._direct: dict = {}
        self._isfile: dict = {}
        self._isdir: dict = {}

    def isfile(self, rel):
        if rel not in self._isfile:
            self._isfile[rel] = (self.root / rel).is_file()
        return self._isfile[rel]

    def isdir(self, rel):
        if rel not in self._isdir:
            self._isdir[rel] = (self.root / rel).is_dir()
        return self._isdir[rel]

    @staticmethod
    def _join(*parts):
        return "/".join(p for p in parts if p and p != ".")

    def _resolve_abs(self, name: str, from_file: str) -> list:
        """Repo files executed by ``import name`` (module + package __init__ chain); [] if external."""
        parts = name.split(".")
        for base in self.roots + [os.path.dirname(from_file)]:
            top = self._join(base, parts[0])
            if not (self.isfile(top + ".py") or self.isdir(top)):
                continue
            return self._chain(base, parts)
        return []

    def _chain(self, base, parts) -> list:
        out = []
        for i in range(1, len(parts) + 1):
            pkg = self._join(base, *parts[:i])
            if self.isfile(pkg + ".py"):
                out.append(pkg + ".py")
                break
            if self.isfile(pkg + "/__init__.py"):
                out.append(pkg + "/__init__.py")
        return out

    def _resolve_rel(self, level: int, module, from_file: str) -> list:
        base = os.path.dirname(from_file)
        for _ in range(level - 1):
            base = os.path.dirname(base)
        out = [base + "/__init__.py"] if self.isfile(self._join(base, "__init__.py")) else []
        return out + (self._chain(base, module.split(".")) if module else [])

    def direct(self, rel: str):
        """(set of repo files imported directly, list of uncertainty reasons)."""
        if rel in self._direct:
            return self._direct[rel]
        deps, why = set(), []
        try:
            tree = ast.parse((self.root / rel).read_bytes(), filename=rel)
        except (OSError, SyntaxError, ValueError) as e:
            self._direct[rel] = (deps, [f"{rel}: unparsable ({type(e).__name__})"])
            return self._direct[rel]
        nodes = list(ast.walk(tree))
        loader_alias, mod_alias = {}, set(MODULES)
        for node in nodes:  # pass 1: names bound to import machinery
            if isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] in MODULES:
                for a in node.names:
                    nm = a.asname or a.name
                    if a.name in LOADERS:
                        loader_alias[nm] = a.name
                    else:
                        mod_alias.add(nm)  # e.g. `from importlib import util as u`
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name.split(".")[0] in MODULES and a.asname:
                        mod_alias.add(a.asname)
        handled = set()
        for node in nodes:  # pass 2: literal loader calls (direct or aliased) resolve like imports
            if isinstance(node, ast.Call):
                fn = node.func
                name = loader_alias.get(fn.id, fn.id) if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
                arg = node.args[0] if node.args else None
                if name in LITERAL_OK and isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value \
                        and not arg.value.startswith(".") and not any(k.arg == "package" for k in node.keywords) \
                        and (isinstance(fn, ast.Name) and (fn.id in loader_alias or fn.id == "__import__")
                             or isinstance(fn, ast.Attribute) and _root(fn) in mod_alias):
                    deps.update(self._resolve_abs(arg.value, rel))
                    handled.add(id(fn))
        for node in nodes:  # pass 3: every other reference to import machinery is uncertain
            ln = getattr(node, "lineno", 0)
            if isinstance(node, ast.Name) and id(node) not in handled and (node.id in LOADERS or node.id in EXEC or node.id in loader_alias):
                why.append(f"{rel}:{ln}: dynamic loading via {node.id} without a literal target")
            elif isinstance(node, ast.Attribute) and id(node) not in handled and (
                    node.attr in LOADERS or (node.attr in ("util", "machinery") and _root(node) in mod_alias)):
                why.append(f"{rel}:{ln}: dynamic loading via .{node.attr} without a literal target")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) > 1 \
                    and isinstance(node.args[1], ast.Constant) and node.args[1].value in (LOADERS | EXEC | {"importlib"}):
                why.append(f"{rel}:{ln}: getattr({node.args[1].value!r}) obtains import machinery")
        for node in nodes:
            if isinstance(node, ast.Import):
                for a in node.names:
                    deps.update(self._resolve_abs(a.name, rel))
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    deps.update(self._resolve_rel(node.level, node.module, rel))
                    base = os.path.dirname(rel)
                    for _ in range(node.level - 1):
                        base = os.path.dirname(base)
                    for a in node.names:  # `from . import x` may name submodules
                        deps.update(self._chain(base, ((node.module or "") + "." + a.name).strip(".").split(".")))
                elif node.module:
                    deps.update(self._resolve_abs(node.module, rel))
                    for a in node.names:
                        if a.name != "*":
                            deps.update(f for f in self._resolve_abs(f"{node.module}.{a.name}", rel))
            elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in node.targets):
                for c in ast.walk(node.value):
                    if isinstance(c, ast.Constant) and isinstance(c.value, str):
                        deps.update(self._resolve_abs(c.value, rel))
        deps.discard(rel)
        self._direct[rel] = (deps, why)
        return self._direct[rel]

    def closure(self, starts):
        """Transitive closure from start files -> (sorted files incl. starts, sorted uncertainty reasons)."""
        seen, why, todo = set(), set(), list(starts)
        while todo:
            f = todo.pop()
            if f in seen:
                continue
            seen.add(f)
            d, w = self.direct(f)
            why.update(w)
            todo.extend(d - seen)
        return sorted(seen), sorted(why)


def init_chain(root: Path, test_path: str) -> list:
    """__init__.py files from the test's directory upward while they exist (pytest package/rootdir resolution).
    Their appearance/removal changes this list, hence the fingerprint."""
    out, d = [], os.path.dirname(test_path)
    while True:
        f = f"{d}/__init__.py" if d else "__init__.py"
        if not (Path(root) / f).is_file():
            break
        out.append(f)
        if not d:
            break
        d = os.path.dirname(d)
    return sorted(out)


def conftest_chain(root: Path, test_path: str) -> list:
    """conftest.py files that pytest would load for a test: every directory from the test's up to the repo root."""
    out, d = [], os.path.dirname(test_path)
    while True:
        c = f"{d}/conftest.py" if d else "conftest.py"
        if (Path(root) / c).is_file():
            out.append(c)
        if not d:
            break
        d = os.path.dirname(d)
    return sorted(out)
