$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
python --version
if ($LASTEXITCODE -ne 0) { throw 'Python is not available on PATH.' }
if (-not (Test-Path '.venv')) { python -m venv .venv }
$pythonExe = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
& $pythonExe -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw 'Could not upgrade pip.' }
& $pythonExe -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Could not install backend requirements.' }
& $pythonExe check_readiness.py
if ($LASTEXITCODE -ne 0) { throw 'Backend readiness checks failed.' }
& $pythonExe -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw 'Database migrations failed.' }
Write-Host 'Backend setup complete.' -ForegroundColor Green
