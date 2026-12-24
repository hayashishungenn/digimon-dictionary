# start-local: launch the DigiDex API + web app locally on Windows.
#
# This starts two background processes (uvicorn + vite) and prints their PIDs
# so you can stop them. The web process is a cmd.exe wrapper around vite, so
# kill its process tree (`taskkill /PID <WEB_PID> /T /F`), not just cmd.exe.
# The API is started with DIGIDEX_ENV=development so the LOCAL review-resolve
# write endpoint is enabled (DIGIDEX_ENV unset/unknown/production = writes 403).
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\dev.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "DigiDex local launch"
Write-Host "  - API: http://localhost:8000/docs"
Write-Host "  - Web: http://localhost:5173"
Write-Host "Stopping: taskkill /PID <PID> /T /F for each PID printed below."

# API (uvicorn) on 8000 — uv run python -m uvicorn avoids the Windows
# "uv trampoline failed to canonicalize script path" error (P0-3).
# Explicit local-dev env: review writes are default-deny otherwise.
$env:DIGIDEX_ENV = "development"
$api = Start-Process -FilePath "uv" -ArgumentList "run","python","-m","uvicorn","apps.api.main:app","--reload","--port","8000" `
    -WorkingDirectory $root -PassThru -WindowStyle Hidden
Write-Host ("API  PID {0}" -f $api.Id)

# Web (vite) on 5173
$web = Start-Process -FilePath "cmd" -ArgumentList "/c","npm run dev" `
    -WorkingDirectory (Join-Path $root "apps\web") -PassThru -WindowStyle Hidden
Write-Host ("WEB  PID {0}" -f $web.Id)

Write-Host ""
Write-Host "Both running. Open http://localhost:5173"
Write-Host ("Stop API: taskkill /PID {0} /T /F" -f $api.Id)
Write-Host ("Stop WEB: taskkill /PID {0} /T /F  (tree kill: also stops the child vite/node process)" -f $web.Id)
