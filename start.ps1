# Starts the Reel Analyzer MCP server and keeps it running. Usage:
#   .\start.ps1            run the server under a supervisor (restarts it if it crashes)
#   .\start.ps1 -ShowUrl   print the secret path to append to your tunnel address
param([switch]$ShowUrl)

$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

# Keep the Python environment on a short path (long Windows paths break some DLLs).
$env:UV_PROJECT_ENVIRONMENT = "$env:USERPROFILE\.reel-analyzer\venv"
$env:HF_HUB_DISABLE_SYMLINKS_WARNING = '1'
$env:PYTHONIOENCODING = 'utf-8'

$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv) {
    $uv = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Recurse -Filter uv.exe -ErrorAction SilentlyContinue |
        Select-Object -First 1 -ExpandProperty FullName
}
if (-not $uv) { throw 'uv not found. Install it with: winget install astral-sh.uv' }
$env:REEL_UV = $uv  # lets the maintenance tool update yt-dlp

if ($ShowUrl) { & $uv run --quiet python server.py --print-url; exit }

$log = "$env:USERPROFILE\.reel-analyzer\server.log"
$ErrorActionPreference = 'Continue'
$quickFails = 0

# Supervisor loop:
#   exit 0 -> stop;  exit 3 -> restart requested (maintenance tool);  anything else -> crash,
#   restart with backoff (5 s, 10 s, 20 s ... up to 5 min while it keeps crashing quickly).
while ($true) {
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 5MB) { Move-Item $log "$log.old" -Force }
    & $uv sync --quiet 2>&1 | Out-File -Append -Encoding utf8 $log
    "==== start $(Get-Date -Format s) ====" | Out-File -Append -Encoding utf8 $log
    $began = Get-Date
    # cmd does the redirection so PowerShell 5.1 doesn't turn Python's stderr lines into errors.
    cmd /c "`"$uv`" run python server.py >> `"$log`" 2>&1"
    $code = $LASTEXITCODE
    "==== exit $code at $(Get-Date -Format s) ====" | Out-File -Append -Encoding utf8 $log
    if ($code -eq 0) { break }
    if ($code -eq 3) { $quickFails = 0; Start-Sleep 2; continue }
    if (((Get-Date) - $began).TotalSeconds -lt 60) { $quickFails++ } else { $quickFails = 0 }
    $wait = [Math]::Min(300, 5 * [Math]::Pow(2, [Math]::Min($quickFails, 6)))
    "==== crashed; restarting in $wait s ====" | Out-File -Append -Encoding utf8 $log
    Start-Sleep -Seconds $wait
}
