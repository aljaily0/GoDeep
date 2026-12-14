$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Backend = Join-Path $Root 'backend'
$Frontend = Join-Path $Root 'frontend'

if (-not (Get-Command python -ErrorAction SilentlyContinue)) { throw 'Python 3.11+ is required. Install Python and enable Add to PATH.' }
if (-not (Get-Command node -ErrorAction SilentlyContinue)) { throw 'Node.js 20+ is required. Install Node.js and reopen PowerShell.' }
$pythonVersion = [version](python -c "import sys; print('.'.join(map(str, sys.version_info[:3])))")
if ($pythonVersion -lt [version]'3.11') { throw 'Python 3.11 or newer is required.' }
$nodeMajor = [int]((node -p "process.versions.node.split('.')[0]"))
if ($nodeMajor -lt 20 -or $nodeMajor -ge 23) { throw 'Node.js 20, 21, or 22 is required.' }

$envFile = Join-Path $Backend '.env'
if (-not (Test-Path $envFile)) {
    $jwt = python -c "import secrets; print(secrets.token_urlsafe(48))"
    $bootstrap = python -c "import secrets; print(secrets.token_urlsafe(48))"
    @"
APP_NAME=AI Business OS
ENVIRONMENT=development
DATABASE_URL=postgresql+psycopg://aurora:CHANGE_ME@localhost:5432/ai_business_os
JWT_SECRET=$jwt
JWT_ALGORITHM=HS256
ACCESS_TOKEN_MINUTES=15
BOOTSTRAP_TOKEN=$bootstrap
CORS_ORIGINS=http://localhost:3000
OPENAI_API_KEY=
OPENAI_MODEL=
"@ | Set-Content -Encoding ascii $envFile
    Write-Host 'Created backend/.env with unique random secrets.' -ForegroundColor Green
} else { Write-Host 'backend/.env already exists; left unchanged.' }

$frontEnv = Join-Path $Frontend '.env.local'
if (-not (Test-Path $frontEnv)) {
    'NEXT_PUBLIC_API_URL=http://127.0.0.1:8000' | Set-Content -Encoding ascii $frontEnv
    Write-Host 'Created frontend/.env.local.' -ForegroundColor Green
}

if (-not (Test-Path (Join-Path $Backend '.venv'))) {
    python -m venv (Join-Path $Backend '.venv')
}
$pythonExe = Join-Path $Backend '.venv\Scripts\python.exe'
& $pythonExe -m pip install --upgrade pip
& $pythonExe -m pip install -r (Join-Path $Backend 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Could not install backend requirements.' }
Push-Location $Backend
try {
    & $pythonExe check_readiness.py
    if ($LASTEXITCODE -ne 0) { throw 'Backend readiness checks failed.' }
    & $pythonExe -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw 'Database migrations failed.' }
} finally { Pop-Location }
Push-Location $Frontend
try { npm install --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency installation failed.' } } finally { Pop-Location }
Write-Host ''
Write-Host 'Setup finished. Run scripts\Start-Backend-Windows.ps1 and scripts\Start-Frontend-Windows.ps1 in two PowerShell windows.' -ForegroundColor Green
Write-Host 'Bootstrap token is stored in backend/.env. Keep that file private.' -ForegroundColor Yellow
