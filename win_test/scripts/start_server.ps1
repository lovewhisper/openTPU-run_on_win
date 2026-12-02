<#
.SYNOPSIS
    Start otpu-server: the openTPU card behind an OpenAI-compatible HTTP API.

.DESCRIPTION
    Runs the server on this Windows host against the XDMA driver, with the same shims
    every other otpu-win tool uses (win_test/otpuwin/compat.py). The server takes the card's
    exclusive lock for its whole life, so stop any otpu-chat / otpu-smi run first, or pass
    -LockWait <seconds> to have it wait for that run to finish.

.PARAMETER Model
    A short name from the table below, or a checkpoint directory. Default lfm2.

.PARAMETER Port
    The port to listen on. Default 8080. Use -Bind 0.0.0.0 to serve the network.

.PARAMETER ApiKey
    Require this bearer token. Repeat for several. Without it the server is open, which is
    only sensible on 127.0.0.1.

.PARAMETER Backend
    board (the real card), board-sim (the Verilator board model), isa (the simulator).
    Default board.

.PARAMETER LogFile
    Append one JSON line per turn here: the messages a client sent and the reply the card
    gave, with the tokens and timings. Default win_test\logs\otpu-server.jsonl. Use off to
    keep it on the console only.

.PARAMETER NoLogConsole
    Write the journal file only; leave stdout to the access log.

.PARAMETER LogMaxChars
    Cut each recorded text field to this many characters. Default 4000.

.PARAMETER LockWait
    Seconds to wait for the card if another process holds it. Default 0 (refuse at once).

.EXAMPLE
    .\start_server.ps1 -Model lfm2 -Port 8080
    Serve on the network with a token:
    .\start_server.ps1 -Model qwen3 -Bind 0.0.0.0 -ApiKey my-secret

.EXAMPLE
    Serve without a token on this machine only, greedy, 4k of KV cache:
    .\start_server.ps1 -Model lfm2 -Greedy -Cap 4096

.EXAMPLE
    Record every turn somewhere else, and keep stdout quiet:
    .\start_server.ps1 -Model lfm2 -LogFile D:\logs\tpu.jsonl -NoLogConsole

.NOTES
    Short names (opentpu/llm/__init__.py MODELS): qwen3, lfm2, qwen35, lfm2-350m,
    lfm2-2.6b, smollm3, phi4-mini, qwen35-2b, qwen35-4b, gemma4.
    Models are read from win_test\models\<dir>.
#>
[CmdletBinding()]
param(
    [string]$Model = "lfm2",
    [string]$Bind = "127.0.0.1",
    [int]$Port = 8080,
    [string[]]$ApiKey,
    [ValidateSet("board", "board-sim", "isa", "rtl")]
    [string]$Backend = "board",
    [string]$Dev = "0",
    [int]$Cap = 2048,
    [int]$MaxNew = 512,
    [double]$LockWait = 0,
    [switch]$Greedy,
    [switch]$Think,
    [double]$SessionTtl = 900,
    [int]$MaxSessions = 8,
    [int]$MaxQueue = 64,
    [string]$LogFile = "",
    [switch]$NoLogConsole,
    [int]$LogMaxChars = 4000,
    [string]$Python,
    [switch]$SmokeTest
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

function Resolve-Python {
    param([string]$Preferred)
    if ($Preferred) { return $Preferred }
    # the interpreter that has numpy + transformers (the one the board tests ran under)
    $venv = "C:\Users\$env:USERNAME\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
    if (Test-Path $venv) { return $venv }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw "otpu-server: no Python found; pass -Python <path to python.exe>"
}

if (-not $Python) { $Python = Resolve-Python }

$env:PYTHONPATH = "$root;$root\otpu_server;$root\win_test" + `
    $(if ($env:PYTHONPATH) { ";$env:PYTHONPATH" } else { "" })

# Where the models live: win_test\models by default (see win_test\README.md).
if (Test-Path "$root\win_test\models") {
    $env:OTPU_MODELS_DIR = "$root\win_test\models"
}

Write-Host "otpu-server: python  $Python"
Write-Host "otpu-server: model   $Model"
Write-Host "otpu-server: listen  http://${Bind}:${Port}/v1"

$args = @("-u", "-m", "otpuserver",
    "--model", $Model, "--backend", $Backend, "--dev", $Dev,
    "--host", $Bind, "--port", $Port,
    "--cap", $Cap, "--max-new", $MaxNew,
    "--lock-wait", $LockWait,
    "--session-ttl", $SessionTtl,
    "--max-sessions", $MaxSessions,
    "--max-queue", $MaxQueue)
if ($ApiKey) { foreach ($k in $ApiKey) { $args += @("--api-key", $k) } }
if ($Greedy) { $args += "--greedy" }
if ($Think) { $args += "--think" }

# the request/response journal (input, output, tokens, timings)
if ($LogFile) { $args += @("--log-file", $LogFile) }
if ($NoLogConsole) { $args += "--no-log-console" }
if ($LogMaxChars -ne 4000) { $args += @("--log-max-chars", $LogMaxChars) }

if ($SmokeTest) {
    # start it, wait for /health, run the checks, stop it again
    Write-Host "otpu-server: smoke test (this loads the model, then serves it)"
    $proc = Start-Process -FilePath $Python -ArgumentList $args -PassThru -NoNewWindow
    try {
        $ok = $false
        for ($i = 0; $i -lt 180; $i++) {
            Start-Sleep -Seconds 2
            try {
                $h = Invoke-RestMethod -Uri "http://${Bind}:${Port}/health" -TimeoutSec 3
                if ($h.status -eq "ok") { $ok = $true; break }
            } catch { }
            if ($proc.HasExited) { throw "otpu-server exited during startup (code $($proc.ExitCode))" }
        }
        if (-not $ok) { throw "otpu-server did not become healthy in 6 minutes" }
        & $Python "$root\otpu_server\tests\test_api_live.py" --url "http://${Bind}:${Port}"
        exit $LASTEXITCODE
    } finally {
        if (-not $proc.HasExited) { $proc.Kill() }
    }
}

& $Python @args
exit $LASTEXITCODE
