# Start the tracker, and pull when a manager emails UPDATE.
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

$requestPath = Join-Path $PSScriptRoot "update.request"
$resultPath = Join-Path $PSScriptRoot "update.result"

function Write-UpdateResult([bool]$Ok, [string]$Output, $Meta) {
    $payload = @{
        ok     = $Ok
        output = $Output
        email  = ""
        name   = ""
    }
    if ($null -ne $Meta) {
        $payload.email = [string]$Meta.email
        $payload.name = [string]$Meta.name
    }
    $json = $payload | ConvertTo-Json -Compress
    [System.IO.File]::WriteAllText($resultPath, $json)
}

function Invoke-TrackerUpdate($Meta) {
    $ErrorActionPreference = "Continue"
    Push-Location -LiteralPath $PSScriptRoot
    try {
        $before = (git rev-parse HEAD 2>&1 | Out-String).Trim()
        if ($LASTEXITCODE -ne 0) {
            Write-UpdateResult $false "git is not available, so the tracker was not updated.`n$before" $Meta
            return $false
        }
        $pull = git pull 2>&1 | Out-String
        if ($LASTEXITCODE -ne 0) {
            Write-UpdateResult $false "git pull failed. The tracker was left running.`n$pull" $Meta
            return $false
        }
        $after = (git rev-parse HEAD 2>&1 | Out-String).Trim()
        if ($before -eq $after) {
            Write-UpdateResult $true "Already up to date. Nothing was restarted.`n$pull" $Meta
            return $false
        }
        $sync = uv sync 2>&1 | Out-String
        $note = "Updated $before to $after.`n$pull"
        if ($LASTEXITCODE -ne 0) {
            $note += "`nuv sync failed. The site will still restart on the new code.`n$sync"
            Write-UpdateResult $false $note $Meta
        } else {
            $note += "`n$sync"
            Write-UpdateResult $true $note $Meta
        }
        return $true
    } finally {
        Pop-Location
    }
}

function Start-Tracker {
    Start-Process -FilePath "uv" -ArgumentList @("run", "python", "run.py", "--no-ssl") `
        -WorkingDirectory $PSScriptRoot -PassThru -NoNewWindow
}

function Stop-Tracker($Proc) {
    if ($null -eq $Proc -or $Proc.HasExited) {
        return
    }
    & taskkill.exe /PID $Proc.Id /T /F | Out-Null
    $Proc.WaitForExit(20000) | Out-Null
}

Write-Host "Watcher on. A manager can email UPDATE."
while ($true) {
    $proc = Start-Tracker
    $restart = $false
    while ($null -ne $proc -and -not $proc.HasExited) {
        if (Test-Path -LiteralPath $requestPath) {
            $raw = ""
            try { $raw = [System.IO.File]::ReadAllText($requestPath) } catch { $raw = "" }
            Remove-Item -LiteralPath $requestPath -Force -ErrorAction SilentlyContinue
            $meta = $null
            if ($raw) {
                try { $meta = $raw | ConvertFrom-Json } catch { $meta = $null }
            }
            Write-Host "Update requested."
            $restart = Invoke-TrackerUpdate $meta
            if ($restart) { break }
        }
        Start-Sleep -Seconds 5
    }
    if (-not $restart) {
        if ($null -eq $proc) { exit 1 }
        exit $proc.ExitCode
    }
    Write-Host "Restarting after update."
    Stop-Tracker $proc
    Start-Sleep -Seconds 2
}
