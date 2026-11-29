param(
    [string]$Course = "微观经济学",
    [string]$DownloadDir = "",
    [switch]$Status,
    [switch]$DownloadOnly,
    [switch]$ExtractOnly,
    [switch]$Stop
)

[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$OutputEncoding = [System.Text.UTF8Encoding]::new()

$ScriptsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptsDir
if (-not $DownloadDir) {
    if ($env:LECTURE_DOWNLOAD_DIR) {
        $DownloadDir = $env:LECTURE_DOWNLOAD_DIR
    } else {
        $DownloadDir = Join-Path $RepoRoot "replays"
    }
}

$BatchScript = Join-Path $ScriptsDir "batch_fetch_course.py"
$CourseDir = Join-Path $DownloadDir $Course
$LockFile = Join-Path $CourseDir "_batch.lock"
$StatusFile = Join-Path $CourseDir "_batch_status.json"
$LogFile = Join-Path $CourseDir "_batch_fetch.log"
$LauncherOut = Join-Path $CourseDir "_launcher_stdout.log"
$LauncherErr = Join-Path $CourseDir "_launcher_stderr.log"

function Get-LiveLockPid {
    if (-not (Test-Path -LiteralPath $LockFile)) { return $null }
    try {
        $lock = Get-Content -LiteralPath $LockFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $proc = Get-Process -Id ([int]$lock.pid) -ErrorAction SilentlyContinue
        if ($proc) { return [int]$lock.pid }
    } catch {}
    return $null
}

if ($Stop) {
    $livePid = Get-LiveLockPid
    if (-not $livePid) {
        Write-Host "[Stop] No active batch process found for '$Course'." -ForegroundColor Yellow
        if (Test-Path -LiteralPath $LockFile) { Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue }
        exit 0
    }
    Stop-Process -Id $livePid -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
    Write-Host "[Stop] Stopped process PID=$livePid." -ForegroundColor Green
    exit 0
}

if ($Status) {
    $livePid = Get-LiveLockPid
    if ($livePid) {
        Write-Host "[Status] Background process running (PID=$livePid)" -ForegroundColor Green
    } else {
        Write-Host "[Status] No active lock process" -ForegroundColor Yellow
    }

    if (Test-Path -LiteralPath $StatusFile) {
        $st = Get-Content -LiteralPath $StatusFile -Raw -Encoding UTF8 | ConvertFrom-Json
        Write-Host ("Course: {0} | Phase: {1} | Mode: {2} | Updated: {3}" -f $st.course, $st.phase, $st.mode, $st.updated_at)
        Write-Host ("Total: {0} | Downloaded: {1}/{0} | Extracted: {2}/{0}" -f $st.total_episodes, $st.downloaded_count, $st.extracted_count)
        if ($st.current_item) {
            Write-Host ("Current: {0}" -f $st.current_item) -ForegroundColor Cyan
        }
        $fd = @($st.failed_downloads) -join ","
        $fe = @($st.failed_extractions) -join ","
        if ($fd -or $fe) {
            Write-Host ("Failures: dl=[{0}] extract=[{1}]" -f $fd, $fe) -ForegroundColor Red
        }
    } else {
        Write-Host "[Status] Status file not found yet: $StatusFile" -ForegroundColor Yellow
    }

    if (Test-Path -LiteralPath $LogFile) {
        Write-Host "`n--- Last 20 Log Lines ---" -ForegroundColor DarkCyan
        Get-Content -LiteralPath $LogFile -Tail 20 -Encoding UTF8
    }
    exit 0
}

if ($DownloadOnly -and $ExtractOnly) {
    Write-Error "Cannot specify both -DownloadOnly and -ExtractOnly."
    exit 2
}

New-Item -ItemType Directory -Path $CourseDir -Force | Out-Null

$existingPid = Get-LiveLockPid
if ($existingPid) {
    Write-Host "[Skip] Batch job already running for '$Course' (PID=$existingPid)." -ForegroundColor Yellow
    Write-Host "Check status: powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Course `"$Course`" -Status"
    exit 0
}

$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) {
    Write-Error "python.exe not found in PATH."
    exit 1
}

$argList = @("`"$BatchScript`"", "--course", "`"$Course`"", "--download-dir", "`"$DownloadDir`"")
if ($DownloadOnly) { $argList += "--download-only" }
if ($ExtractOnly) { $argList += "--extract-only" }

$proc = Start-Process -FilePath $pyCmd.Source `
    -ArgumentList $argList `
    -WorkingDirectory $RepoRoot `
    -WindowStyle Hidden `
    -RedirectStandardOutput $LauncherOut `
    -RedirectStandardError $LauncherErr `
    -PassThru

Write-Host "[Started] Launched detached batch job for '$Course' (PID=$($proc.Id))" -ForegroundColor Green
Write-Host "Status JSON : $StatusFile"
Write-Host "Live Log    : $LogFile"
Write-Host "Check Status: powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Course `"$Course`" -Status"
Write-Host "Stop Job    : powershell -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Course `"$Course`" -Stop"
