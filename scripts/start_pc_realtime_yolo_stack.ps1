$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} catch {
}

$Root = Split-Path -Parent $PSScriptRoot
$PythonExe = "D:\Program\Anaconda_envs\envs\moss-tts-nano\python.exe"
$OpenBrowser = $true

function Write-Step {
    param([string]$Message)
    Write-Host "[PuppyPi] $Message" -ForegroundColor Cyan
}

function Write-Warn {
    param([string]$Message)
    Write-Host "[WARN] $Message" -ForegroundColor Yellow
}

function PsQuote {
    param([string]$Value)
    return "'" + ($Value -replace "'", "''") + "'"
}

function Assert-File {
    param(
        [string]$Path,
        [string]$Name
    )

    if (-not (Test-Path -LiteralPath $Path)) {
        throw "$Name not found: $Path"
    }
}

function Start-PythonWindow {
    param(
        [string]$Title,
        [string]$ScriptPath,
        [string[]]$ScriptArgs
    )

    Assert-File -Path $ScriptPath -Name $Title

    $quotedArgs = @()
    foreach ($arg in $ScriptArgs) {
        $quotedArgs += (PsQuote $arg)
    }

    $command = @(
        "`$Host.UI.RawUI.WindowTitle = $(PsQuote $Title)"
        "Set-Location -LiteralPath $(PsQuote $Root)"
        "& $(PsQuote $PythonExe) $(PsQuote $ScriptPath) $($quotedArgs -join ' ')"
    ) -join "; "

    Start-Process `
        -FilePath "powershell.exe" `
        -ArgumentList @("-NoExit", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $command) `
        -WorkingDirectory $Root | Out-Null
}

function Wait-Http {
    param(
        [string]$Name,
        [string]$Url,
        [int]$TimeoutSec = 20
    )

    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2
            if ($response.StatusCode -ge 200 -and $response.StatusCode -lt 500) {
                Write-Step "$Name ready: $Url"
                return $true
            }
        } catch {
            Start-Sleep -Milliseconds 600
        }
    }

    Write-Warn "$Name not ready yet: $Url"
    return $false
}

Write-Step "checking files..."
Assert-File -Path $PythonExe -Name "Python"

$mainServer = Join-Path $Root "pc\pc_local_av_validation_server.py"
$frameReceiver = Join-Path $Root "puppypi_camera_bridge\pc_puppypi_frame_receiver.py"
$yoloServer = Join-Path $Root "yolo_detection\pc_yolov8s_vision_server.py"
$redVisionServer = Join-Path $Root "yolo_detection\pc_red_object_vision_server.py"
$voiceVisualBridge = Join-Path $Root "pc\pc_voice_visual_task_bridge.py"

Assert-File -Path $mainServer -Name "Main web/API server"
Assert-File -Path $frameReceiver -Name "PuppyPi frame receiver"
Assert-File -Path $yoloServer -Name "YOLO vision server"
Assert-File -Path $redVisionServer -Name "Red object vision server"
Assert-File -Path $voiceVisualBridge -Name "Voice visual task bridge"

Write-Step "starting PC web/API server..."
Start-PythonWindow `
    -Title "PuppyPi Web API - 8787" `
    -ScriptPath $mainServer `
    -ScriptArgs @("--host", "0.0.0.0", "--port", "8787", "--debug", "1")
Wait-Http -Name "Web/API" -Url "http://127.0.0.1:8787/puppypi_camera_rtc.html" -TimeoutSec 15 | Out-Null

Write-Step "starting PuppyPi camera frame receiver..."
Start-PythonWindow `
    -Title "PuppyPi Camera Receiver - 8877" `
    -ScriptPath $frameReceiver `
    -ScriptArgs @("--host", "0.0.0.0", "--port", "8877")
Wait-Http -Name "Frame receiver" -Url "http://127.0.0.1:8877/health" -TimeoutSec 15 | Out-Null

Write-Step "starting YOLOv8s vision server..."
Start-PythonWindow `
    -Title "PuppyPi YOLO Vision - 8890" `
    -ScriptPath $yoloServer `
    -ScriptArgs @(
        "--image-url", "http://127.0.0.1:8877/latest",
        "--host", "0.0.0.0",
        "--port", "8890",
        "--conf", "0.35",
        "--detect-hz", "5",
        "--debug", "1"
    )
Wait-Http -Name "YOLO vision" -Url "http://127.0.0.1:8890/health" -TimeoutSec 25 | Out-Null

Write-Step "starting red object vision server..."
Start-PythonWindow `
    -Title "PuppyPi Red Object Vision - 8891" `
    -ScriptPath $redVisionServer `
    -ScriptArgs @(
        "--image-url", "http://127.0.0.1:8877/latest",
        "--host", "0.0.0.0",
        "--port", "8891",
        "--detect-hz", "5",
        "--debug", "1"
    )
Wait-Http -Name "Red object vision" -Url "http://127.0.0.1:8891/health" -TimeoutSec 15 | Out-Null

Write-Step "starting voice text -> visual task bridge..."
Start-PythonWindow `
    -Title "PuppyPi Voice Visual Bridge - 8790" `
    -ScriptPath $voiceVisualBridge `
    -ScriptArgs @(
        "--voice-state-url", "http://127.0.0.1:8787/api/voice_text/state",
        "--host", "0.0.0.0",
        "--port", "8790",
        "--debug", "1"
    )
Wait-Http -Name "Voice visual bridge" -Url "http://127.0.0.1:8790/health" -TimeoutSec 15 | Out-Null

Write-Host ""
Write-Step "PC stack launched."
Write-Host "  Web page:           http://127.0.0.1:8787/puppypi_camera_rtc.html"
Write-Host "  PuppyPi preview:    http://127.0.0.1:8877/preview"
Write-Host "  YOLO preview:       http://127.0.0.1:8890/preview"
Write-Host "  YOLO state:         http://127.0.0.1:8890/latest_vision_state"
Write-Host "  Red preview:        http://127.0.0.1:8891/preview"
Write-Host "  Red state:          http://127.0.0.1:8891/latest_vision_state"
Write-Host "  Visual task state:  http://127.0.0.1:8790/api/visual_motion/state"
Write-Host "  LAN access note:    PuppyPi should use your PC LAN IP, for example http://<PC_IP>:8787/api/motion/next"
Write-Host ""
Write-Warn "If a service window reports 'address already in use', close the old window or stop the old Python process, then run this script again."

if ($OpenBrowser) {
    Start-Process "http://127.0.0.1:8787/puppypi_camera_rtc.html" | Out-Null
}

Read-Host "Press Enter to close this launcher window. Service windows will keep running"
