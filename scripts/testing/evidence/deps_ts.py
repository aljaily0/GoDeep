"""TypeScript/JS dependency analysis via the repo's own ``typescript`` (``ts_imports.mjs``).

Relative specifiers are resolved on disk; bare package specifiers are covered by the package-lock
fingerprint (profile ``dependency_files``).  tsconfig ``paths``/``baseUrl`` aliases are not resolved
and mark the closure uncertain.  Missing node/typescript raises ``DepsUnavailable`` -> UNKNOWN.
"""
from __future__ import annotations

import json
import posixpath
import shutil
import subprocess
from pathlib import Path

from .fingerprint import expand

EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json")
HERE = Path(__file__).resolve().parent


class DepsUnavailable(Exception):
    pass


class TsGraph:
    def __init__(self, root: Path, project: str = "frontend", tsmain: Path | None = None):
        self.root, self.project, self._tsmain = Path(root), project, tsmain
        self._imports: dict = {}
        self.aliases = False
        try:
            co = json.loads((self.root / project / "tsconfig.json").read_text("utf-8")).get("compilerOptions", {})
            self.aliases = bool(co.get("paths") or co.get("baseUrl"))
        except (OSError, ValueError):
            pass

    def _specifiers(self, files):
        todo = [f for f in files if f not in self._imports]
        if not todo:
            return
        if not self._imports:  # one node start-up for the whole project instead of one per unit
            todo = sorted(set(todo) | set(expand(self.root, [f"{self.project}/**/*.ts", f"{self.project}/**/*.tsx"])))
        node = shutil.which("node")
        tsmain = self._tsmain or self.root / self.project / "node_modules" / "typescript" / "lib" / "typescript.js"
        if not node or not tsmain.is_file():
            raise DepsUnavailable("node or frontend/node_modules/typescript unavailable")
        try:
            r = subprocess.run([node, str(HERE / "ts_imports.mjs"), str(tsmain)], input=json.dumps([str(self.root / f) for f in todo]),
                               capture_output=True, text=True, timeout=120)
            data = json.loads(r.stdout)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            raise DepsUnavailable(f"ts_imports failed: {type(e).__name__}") from e
        for f in todo:
            self._imports[f] = data.get(str(self.root / f))

    def _resolve(self, spec: str, from_file: str):
        base = posixpath.normpath(posixpath.join(posixpath.dirname(from_file), spec))
        cands = [base] + [base + e for e in EXTS] + [f"{base}/index{e}" for e in EXTS]
        for c in cands:
            if (self.root / c).is_file():
                return c
        return None

    def closure(self, starts):
        seen, why, todo = set(), set(), list(starts)
        while todo:
            batch = [f for f in dict.fromkeys(todo) if f not in seen]
            todo = []
            if not batch:
                break
            seen.update(batch)
            self._specifiers(batch)
            for f in batch:
                info = self._imports.get(f)
                if info is None:
                    why.add(f"{f}: could not be parsed")
                    continue
                specs = info["specs"]
                why.update(f"{f}:{ln}: dynamic import()/require() with non-literal argument" for ln in info["dynamic"])
                for s in specs:
                    if s.startswith("."):
                        r = self._resolve(s, f)
                        if r and r not in seen:
                            todo.append(r)
                        elif not r:
                            why.add(f"{f}: unresolved relative import {s!r}")
                    elif self.aliases and not s.startswith("node:"):
                        why.add(f"{f}: tsconfig aliases present; bare import {s!r} cannot be attributed")
        return sorted(seen), sorted(why)
