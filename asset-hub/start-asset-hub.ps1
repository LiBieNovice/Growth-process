param(
    [int]$StartPort = 18080,
    [int]$EndPort = 18090,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$shell = New-Object -ComObject WScript.Shell

function Show-LauncherError([string]$Message) {
    [void]$shell.Popup($Message, 0, "Asset Hub", 16)
}

function Test-LocalPortOpen([int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $pending = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        if (-not $pending.AsyncWaitHandle.WaitOne(250, $false)) { return $false }
        $client.EndConnect($pending)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Test-AssetHub([int]$Port) {
    if (-not (Test-LocalPortOpen $Port)) { return $false }
    try {
        $response = Invoke-WebRequest -Uri ("http://127.0.0.1:{0}/healthz" -f $Port) -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        return (
            $response.StatusCode -eq 200 -and
            $response.Content -match '"status"\s*:\s*"ok"' -and
            $response.Content -match '"database"\s*:\s*"ok"'
        )
    } catch {
        return $false
    }
}

function Write-LauncherLog([string]$Message) {
    try {
        $logDir = Join-Path $root "logs"
        if (-not (Test-Path -LiteralPath $logDir)) {
            New-Item -ItemType Directory -Path $logDir | Out-Null
        }
        $stamp = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
        Add-Content -LiteralPath (Join-Path $logDir "launcher.log") -Value ("{0} {1}" -f $stamp, $Message) -Encoding UTF8
    } catch {
        # Logging must never prevent the application from starting.
    }
}

function Open-AssetHub([int]$Port) {
    if (-not $NoBrowser) {
        Start-Process ("http://127.0.0.1:{0}/" -f $Port)
    }
}

try {
    # A second double-click reuses the running instance instead of starting another one.
    for ($port = $StartPort; $port -le $EndPort; $port++) {
        if (Test-AssetHub $port) {
            Write-LauncherLog ("Already running on port {0}; opening browser." -f $port)
            Open-AssetHub $port
            exit 0
        }
    }

    $selectedPort = 0
    for ($port = $StartPort; $port -le $EndPort; $port++) {
        if (-not (Test-LocalPortOpen $port)) {
            $selectedPort = $port
            break
        }
    }
    if ($selectedPort -eq 0) {
        Show-LauncherError ("Asset Hub could not find a free port between {0} and {1}. Close the program using that port and try again." -f $StartPort, $EndPort)
        exit 1
    }

    $python = Join-Path $root ".venv\Scripts\python.exe"
    $entry = Join-Path $root "run.py"
    if (-not (Test-Path -LiteralPath $python)) {
        Show-LauncherError ("The Python environment is missing: {0}`nRecreate it from requirements.txt in the asset-hub folder." -f $python)
        exit 1
    }
    if (-not (Test-Path -LiteralPath $entry)) {
        Show-LauncherError ("The application entry point is missing: {0}" -f $entry)
        exit 1
    }

    $logDir = Join-Path $root "logs"
    if (-not (Test-Path -LiteralPath $logDir)) {
        New-Item -ItemType Directory -Path $logDir | Out-Null
    }
    $outLog = Join-Path $logDir "server-out.log"
    $errLog = Join-Path $logDir "server-error.log"

    $env:ASSET_DATA_DIR = Join-Path $root "data"
    # Listen on all interfaces so devices on the same trusted LAN can connect.
    # The local browser still opens http://127.0.0.1:<port>/; share the computer's
    # Wi-Fi IPv4 address with colleagues, for example http://192.168.1.29:8080/.
    $env:ASSET_HOST = "0.0.0.0"
    $env:ASSET_PORT = [string]$selectedPort
    $env:ASSET_THREADS = "8"
    $env:PYTHONUTF8 = "1"
    $env:PYTHONIOENCODING = "utf-8"
    $env:PYTHONUNBUFFERED = "1"

    Write-LauncherLog ("Starting server on port {0}." -f $selectedPort)
    $process = Start-Process -FilePath $python -ArgumentList @("run.py") -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru

    $deadline = (Get-Date).AddSeconds(45)
    $healthy = $false
    while ((Get-Date) -lt $deadline) {
        if (Test-AssetHub $selectedPort) {
            $healthy = $true
            break
        }
        if ($process.HasExited) { break }
        Start-Sleep -Milliseconds 300
    }

    if ($healthy) {
        Write-LauncherLog ("Started successfully: pid={0}, url=http://127.0.0.1:{1}/" -f $process.Id, $selectedPort)
        Open-AssetHub $selectedPort
        exit 0
    }

    $detail = ""
    if (Test-Path -LiteralPath $errLog) {
        $tail = Get-Content -LiteralPath $errLog -Tail 4 -ErrorAction SilentlyContinue
        if ($tail) { $detail = "`n" + ($tail -join " | ") }
    }
    Write-LauncherLog ("Startup failed on port {0}.{1}" -f $selectedPort, $detail)
    Show-LauncherError ("Asset Hub did not start. See {0} for details.{1}" -f $logDir, $detail)
    exit 1
} catch {
    Write-LauncherLog ("Launcher error: " + $_.Exception.Message)
    Show-LauncherError ("Asset Hub launcher error: " + $_.Exception.Message)
    exit 1
}
