$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Frontend = Join-Path $Root 'frontend'
if (-not (Get-Command npm -ErrorAction SilentlyContinue)) { throw 'npm is not available on PATH.' }
if (-not (Test-Path (Join-Path $Frontend 'node_modules'))) { throw 'Run scripts\Setup-Windows.ps1 first.' }
Push-Location $Frontend
try { npm run dev; if ($LASTEXITCODE -ne 0) { throw 'Frontend server exited with an error.' } } finally { Pop-Location }
