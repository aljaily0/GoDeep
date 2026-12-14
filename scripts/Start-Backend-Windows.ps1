$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Backend = Join-Path $Root 'backend'
$pythonExe = Join-Path $Backend '.venv\Scripts\python.exe'
if (-not (Test-Path $pythonExe)) { throw 'Run scripts\Setup-Windows.ps1 first.' }
Push-Location $Backend
try {
    & $pythonExe check_readiness.py
    if ($LASTEXITCODE -ne 0) { throw 'Backend readiness checks failed.' }
    & $pythonExe -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw 'Database migrations failed.' }
    & $pythonExe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
    if ($LASTEXITCODE -ne 0) { throw 'Backend server exited with an error.' }
} finally { Pop-Location }
