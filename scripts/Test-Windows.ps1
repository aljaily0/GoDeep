$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Backend = Join-Path $Root 'backend'
$Frontend = Join-Path $Root 'frontend'
$pythonExe = Join-Path $Backend '.venv\Scripts\python.exe'
if (-not (Test-Path $pythonExe)) { throw 'Run scripts\Setup-Windows.ps1 first.' }
Push-Location $Backend
try {
    & $pythonExe check_readiness.py
    if ($LASTEXITCODE -ne 0) { throw 'Backend readiness checks failed.' }
    & $pythonExe -m compileall -q app alembic tests
    if ($LASTEXITCODE -ne 0) { throw 'Python compilation failed.' }
    & $pythonExe -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw 'Backend tests failed.' }
} finally { Pop-Location }
Push-Location $Frontend
try {
    npm run typecheck
    if ($LASTEXITCODE -ne 0) { throw 'Frontend TypeScript check failed.' }
    npm run build
    if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed.' }
} finally { Pop-Location }
Write-Host 'Checks passed.' -ForegroundColor Green
