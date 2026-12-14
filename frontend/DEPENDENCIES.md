# Frontend dependency policy

- `package.json` is the authoritative direct-dependency manifest. Direct dependencies are pinned to exact versions.
- Run `npm install --no-audit --no-fund` from this directory after changing dependencies. Commit the generated `package-lock.json` so CI and developer installs can use `npm ci`.
- The prior root-level `package-lock.json` was not a valid frontend lock: it contained only a stale root package version and no dependency graph, so it was removed.
- This source bundle was prepared without registry access; a complete lockfile could not be generated here. Until the lockfile is generated and committed in a network-enabled environment, setup uses `npm install` rather than `npm ci`.
