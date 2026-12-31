# Start the tracker and start it again if an email update restarts it.
# Mail settings live in smtp.local.ps1 and are not printed.
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$mail = Join-Path $PSScriptRoot "smtp.local.ps1"
if (Test-Path -LiteralPath $mail) {
    $first = Get-Content -LiteralPath $mail -TotalCount 1
    if ($first -match '@echo') {
        Write-Host "smtp.local.ps1 is the cmd script. Delete it and copy smtp.local.ps1.example instead."
        exit 1
    }
    . $mail
}

if ([string]::IsNullOrWhiteSpace($env:SMTP_HOST)) {
    Write-Host "Mail: off"
} else {
    Write-Host "Mail: on"
}

# A file change must not reload the server in the middle of a pull.
$env:SDC_RELOAD = "0"
$env:GIT_TERMINAL_PROMPT = "0"

$watcherPath = Join-Path $PSScriptRoot "update.watcher"
$restartPath = Join-Path $PSScriptRoot "update.restart"
$stopPath = Join-Path $PSScriptRoot "update.stop"
[System.IO.File]::WriteAllText($watcherPath, "$PID")

function Start-Tracker {
    Start-Process -FilePath "uv" -ArgumentList @("run", "python", "run.py", "--no-ssl") `
        -WorkingDirectory $PSScriptRoot -PassThru -NoNewWindow
}

Write-Host "Tracker starting. Reload is off. A manager can email UPDATE."
$failures = 0
try {
    while ($true) {
        if (Test-Path -LiteralPath $stopPath) {
            Remove-Item -LiteralPath $stopPath -Force -ErrorAction SilentlyContinue
            break
        }
        if (Test-Path -LiteralPath $restartPath) {
            Remove-Item -LiteralPath $restartPath -Force -ErrorAction SilentlyContinue
            Start-Sleep -Seconds 3
        }
        $proc = Start-Tracker
        if ($null -eq $proc) {
            Start-Sleep -Seconds 5
            continue
        }
        $started = Get-Date
        while (-not $proc.HasExited) {
            Start-Sleep -Seconds 2
        }
        if (((Get-Date) - $started).TotalSeconds -lt 8) {
            $failures += 1
            Write-Host "Tracker stopped immediately ($failures)."
            if ($failures -ge 5) {
                Write-Host "Stopped trying. Start it by hand once uv run python run.py --no-ssl works."
                break
            }
            Start-Sleep -Seconds 10
            continue
        }
        $failures = 0
        Write-Host "Tracker stopped. Starting it again."
        Start-Sleep -Seconds 2
    }
} finally {
    Remove-Item -LiteralPath $watcherPath -Force -ErrorAction SilentlyContinue
}
