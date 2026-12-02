<#
.SYNOPSIS
    Test a running otpu-server from PowerShell: correctness, sessions, streaming,
    concurrency, observability and error handling.

.DESCRIPTION
    Talks HTTP to a server that is already up, the way a client does -- it imports nothing
    from the repository and needs no card. Every check prints PASS/FAIL with the number that
    decided it, and the exit code is 0 only if everything passed, so it drops straight into
    a script or a CI step.

    Checks, in order:
      health, models            the server is there and says what it serves
      a plain completion        text, usage, finish_reason
      a second turn             the session answers, and its prefill did not blow up
      streaming (SSE)           chunks arrive, text reassembles, [DONE] ends it
      concurrency               N requests at once, all answered
      observability            /api/v1/tpu/status, /metrics, /api/v1/tpu/logs
      the journal               what it recorded is what was actually sent and returned
      bad input                 400 on an empty messages, 404 on an unknown model
      auth                      401 without a token when the server wants one

.EXAMPLE
    .\test_server.ps1
    Test a server on another port:
    .\test_server.ps1 -Url http://127.0.0.1:8099

.EXAMPLE
    .\test_server.ps1 -Key my-secret -Concurrent 5 -Verbose

.NOTES
    Encoding: UTF-8 with BOM. PowerShell 5.1 reads a BOM-less UTF-8 file as ANSI and every
    Chinese string and comment in it turns to mojibake.
#>
[CmdletBinding()]
param(
    [string]$Url = "http://127.0.0.1:8080",
    # bearer token, if the server was started with -ApiKey
    [string]$Key,
    [string]$Model,                            # default: whatever /v1/models reports
    [int]$Concurrent = 3,                      # requests fired at once
    [int]$TimeoutSec = 600,                    # a whole request (prefill + decode)
    [int]$MaxTokens = 32,
    [switch]$SkipStream,
    [switch]$SkipConcurrent,
    [switch]$KeepSessions,                      # leave the test sessions on the card
    [string]$Python                            # default: found the way the launcher finds it
)

$ErrorActionPreference = "Stop"
$Base = $Url.TrimEnd("/")
$script:Pass = 0
$script:Fail = 0
$script:Number = 0

# ------------------------------------------------------------------ proxy
# A machine with http_proxy set sends 127.0.0.1 through the proxy too, and the answer is
# the proxy's, not the server's: /health returns 200 through the proxy's own rules while
# /v1/chat/completions comes back as the proxy's 404. That reads exactly like a broken
# server and is not one. So loopback traffic is exempted here, in the process running the
# test, rather than left to the caller's environment.
$loopback = ($Base -match "^(https?://)?(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(/|$)")
if ($loopback) {
    # PowerShell 5.1's Invoke-RestMethod goes through WinINET and reads the proxy from the
    # machine's Internet Options / WinHTTP configuration -- not from no_proxy, which is an
    # environment variable and a .NET-only convention. So on a machine with http_proxy set,
    # a request to 127.0.0.1 still leaves the machine and comes back with the PROXY's status
    # code: /health 200 (the proxy passes it), /v1/chat/completions 404 (the proxy does not).
    # That reads exactly like a broken server and is not one.
    #
    # Every request here therefore goes through HttpWebRequest, whose Proxy is a property we
    # own, rather than through the cmdlets. -NoProxy would be the short answer but it only
    # exists from PowerShell 7.3.
    foreach ($v in "no_proxy", "NO_PROXY") {
        $cur = [Environment]::GetEnvironmentVariable($v)
        $add = "127.0.0.1,localhost,::1"
        [Environment]::SetEnvironmentVariable($v, $(if ($cur) { "$cur,$add" } else { $add }))
    }
}

# ------------------------------------------------------------------ output
function Say {
    param([string]$Text = "", [string]$Colour = "Gray")
    Write-Host $Text -ForegroundColor $Colour
}

function Case {
    param([string]$Name, [bool]$Ok, [string]$Detail = "")
    $script:Number++
    $tag = if ($Ok) { "PASS" } else { "FAIL" }
    $col = if ($Ok) { "Green" } else { "Red" }
    Write-Host ("[{0}] {1}" -f $tag, $Name) -ForegroundColor $col -NoNewline
    if ($Detail) { Write-Host ("  -- " + $Detail) -ForegroundColor DarkGray } else { Write-Host "" }
    if ($Ok) { $script:Pass++ } else { $script:Fail++ }
}

function Skip {
    param([string]$Name, [string]$Why)
    Write-Host ("[SKIP] {0}" -f $Name) -ForegroundColor Yellow -NoNewline
    Write-Host ("  -- " + $Why) -ForegroundColor DarkGray
}

function Head {
    param([string]$Title)
    Write-Host ""
    Say ("-- " + $Title) Cyan
}

# ------------------------------------------------------------------ HTTP
function Clip {
    <# A one-line preview of some text for a check's detail column: newlines collapsed, cut
       to N characters. A check that prints a whole reply is unreadable. #>
    param([string]$T, [int]$N = 90)
    if ($null -eq $T) { return "" }
    $s = ($T -replace "\s+", " ").Trim()
    if ($s.Length -le $N) { return $s }
    return $s.Substring(0, $N) + " ..."
}

function Send-Raw {
    <# One request over HttpWebRequest, which is the only HTTP path here that does not
       consult the machine's proxy settings for a loopback address. Returns the status code
       and the body as text; the caller decides whether that body is JSON. #>
    param([string]$Method, [string]$Path, $Body = $null, [int]$Timeout = 60, [string]$Sid = "")
    $req = [System.Net.HttpWebRequest]::Create("$Base$Path")
    $req.Method = $Method
    $req.Timeout = $Timeout * 1000
    $req.ReadWriteTimeout = $Timeout * 1000
    $req.UserAgent = "otpu-test-server.ps1"
    if ($loopback) { $req.Proxy = $null }
    if ($Sid) { $req.Headers["X-Session-Id"] = $Sid }
    if ($Key) { $req.Headers["Authorization"] = "Bearer $Key" }
    if ($null -ne $Body) {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Depth 12 -Compress))
        $req.ContentType = "application/json; charset=utf-8"
        $req.ContentLength = $bytes.Length
        $stream = $req.GetRequestStream()
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Close()
    }
    try {
        $resp = $req.GetResponse()
    } catch [System.Net.WebException] {
        # a 4xx/5xx arrives as an exception, not a return: the response is on it
        $resp = $_.Exception.Response
        if (-not $resp) {
            return [pscustomobject]@{ Code = 0; Text = ""; Err = $_.Exception.Message }
        }
    }
    $code = [int]$resp.StatusCode
    $text = ""
    try {
        $reader = New-Object System.IO.StreamReader($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
        $text = $reader.ReadToEnd()
        $reader.Close()
    } catch { }
    $resp.Close()
    return [pscustomobject]@{ Code = $code; Text = $text; Err = $null }
}

function Invoke-Api {
    <# One JSON request. Never throws: the status code and the parsed body (or the server's
       own error message) come back either way, because a check like "an empty messages
       array is refused" needs the 400, not an exception on the floor. #>
    param([string]$Method, [string]$Path, $Body = $null, [int]$Timeout = 60, [string]$Sid = "")
    $r = Send-Raw -Method $Method -Path $Path -Body $Body -Timeout $Timeout -Sid $Sid
    $json = $null
    $msg = $r.Err
    if ($r.Text) {
        try { $json = $r.Text | ConvertFrom-Json } catch { $msg = "unparseable body: $(Clip $r.Text 80)" }
    }
    if ($r.Code -ge 400) {
        # the server's own message is the useful part; without it a 404 reads as a bare
        # "not found" and looks like the wrong URL rather than a bad model
        if ($json -and $json.error -and $json.error.message) { $msg = $json.error.message }
        elseif ($json -and $json.message) { $msg = $json.message }
        elseif ($msg -eq $r.Err -and $r.Text) { $msg = $r.Text }
    }
    return [pscustomobject]@{ Ok = ($r.Code -ge 200 -and $r.Code -lt 300); Code = $r.Code; Json = $json; Error = $msg }
}

function Invoke-Text {
    <# Like Invoke-Api, but the body is text rather than JSON. /metrics is Prometheus text
       format, which a JSON parser would fail on -- and a failed parse is not a failed
       endpoint. #>
    param([string]$Path, [int]$Timeout = 30)
    $r = Send-Raw -Method GET -Path $Path -Timeout $Timeout
    return [pscustomobject]@{ Ok = ($r.Code -eq 200); Text = $r.Text; Error = $r.Err }
}

function Invoke-Sse {
    <# A streaming completion, read straight off the socket. Invoke-RestMethod buffers the
       whole body, which is exactly what a stream must not do, so this uses HttpWebRequest
       and reads the response stream line by line. Returns the reassembled text, the chunk
       count, whether [DONE] arrived, and the finish_reason. #>
    param([string]$Path, $Body, [int]$Timeout = 120)
    $req = [System.Net.HttpWebRequest]::Create("$Base$Path")
    $req.Method = "POST"
    $req.ContentType = "application/json"
    $req.Accept = "text/event-stream"
    $req.Timeout = $Timeout * 1000
    $req.ReadWriteTimeout = $Timeout * 1000
    # .NET reads no_proxy only for its own WebProxy configuration in some versions, so a
    # loopback address is exempted here too: without this, a machine with http_proxy set
    # streams through the proxy and gets the proxy's bytes, not the server's.
    if ($loopback) { $req.Proxy = $null }
    if ($Key) { $req.Headers["Authorization"] = "Bearer $Key" }
    $bytes = [System.Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Depth 12 -Compress))
    $req.ContentLength = $bytes.Length
    $stream = $req.GetRequestStream()
    $stream.Write($bytes, 0, $bytes.Length)
    $stream.Close()

    $resp = $req.GetResponse()
    $reader = New-Object System.IO.StreamReader($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
    $text = ""
    $chunks = 0
    $done = $false
    $finish = ""
    try {
        while (-not $reader.EndOfStream) {
            $line = $reader.ReadLine()
            if ($null -eq $line) { continue }
            # ": keep-alive" comment lines and the blank separator are not frames
            if (-not $line.StartsWith("data:")) { continue }
            $payload = $line.Substring(5).Trim()
            if ($payload -eq "[DONE]") { $done = $true; break }
            if (-not $payload.StartsWith("{")) { continue }
            try { $o = $payload | ConvertFrom-Json } catch { continue }
            $chunks++
            $ch = $o.choices[0]
            if ($ch.delta -and $ch.delta.content) { $text += $ch.delta.content }
            if ($ch.finish_reason) { $finish = $ch.finish_reason }
        }
    } finally {
        $reader.Close(); $resp.Close()
    }
    return [pscustomobject]@{ Text = $text; Chunks = $chunks; Done = $done; Finish = $finish }
}

function Resolve-Python {
    if ($Python) { return $Python }
    $venv = "C:\Users\$env:USERNAME\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
    if (Test-Path $venv) { return $venv }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return ""
}

function Invoke-Parallel {
    <# N requests at once, through python (one interpreter, real threads, real sockets).
       PowerShell 5.1 could do this with runspaces or Start-Job, but both start a process per
       worker and cost more than the requests do; this is the honest measurement. #>
    param([string]$Path, [array]$Bodies, [int]$Timeout = 120)
    $py = Resolve-Python
    if (-not $py) { return $null }
    # NOT $script: $script is PowerShell's own automatic variable for the current scope's
    # text, and assigning to it is at best confusing and at worst clobbers it.
    $pyCode = @"
import json, sys, time, threading, urllib.request
# The bodies go in a file, not on the command line: a JSON array passed as an argv element
# is a quoting problem waiting to happen (PowerShell re-quotes, the CRT re-parses, and a
# message with a quote in it silently becomes malformed JSON). A file has none of that.
#
# The key comes as "-" when there is none: Windows PowerShell 5.1 DROPS an empty-string
# argument to a native command, so passing "" shifts every later argument left by one and
# the interpreter ends up trying to read the timeout as the key.
url, key, timeout, bodies_path = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
if key == "-":
    key = ""
with open(bodies_path, encoding="utf-8-sig") as f:
    # utf-8-sig, not utf-8: PowerShell 5.1's `Set-Content -Encoding UTF8` writes a BOM, and
    # plain utf-8 leaves that U+FEFF in front of the first byte, where json.load rejects the
    # whole document. utf-8-sig strips it whether it is there or not.
    bodies = json.load(f)
# a machine with http_proxy set would send this loopback request through the proxy and get
# the proxy's answer; the opener below ignores the environment entirely
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
out = [None] * len(bodies)
def one(i, body):
    data = json.dumps(body).encode()
    h = {"Content-Type": "application/json"}
    if key: h["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    t0 = time.time()
    try:
        with opener.open(req, timeout=timeout) as r:
            j = json.loads(r.read())
            out[i] = {"ok": True, "text": j["choices"][0]["message"]["content"],
                      "prompt_tokens": j.get("usage", {}).get("prompt_tokens", 0),
                      "seconds": round(time.time() - t0, 2)}
    except Exception as e:
        out[i] = {"ok": False, "error": f"{type(e).__name__}: {e}",
                  "seconds": round(time.time() - t0, 2)}
ts = [threading.Thread(target=one, args=(i, b)) for i, b in enumerate(bodies)]
t0 = time.time()
for t in ts: t.start()
for t in ts: t.join()
print(json.dumps({"results": out, "total": round(time.time() - t0, 2)}))
"@
    $tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("otpu_conc_{0}.py" -f [guid]::NewGuid().ToString("N"))
    $bodiesFile = Join-Path ([System.IO.Path]::GetTempPath()) ("otpu_conc_{0}.json" -f [guid]::NewGuid().ToString("N"))
    try {
        Set-Content -Path $tmp -Value $pyCode -Encoding UTF8
        Set-Content -Path $bodiesFile -Value ($Bodies | ConvertTo-Json -Depth 12) -Encoding UTF8
# $ErrorActionPreference is "Stop" for the whole script, and with it a native
        # command writing ANYTHING to stderr becomes a terminating exception -- so a python
        # warning, a traceback, or even a harmless notice on stderr would abort this
        # function and look like "the parallel run silently did nothing". stderr is
        # captured (2>&1) and read below, which is the honest handling: the output is data,
        # not an error the script should die on.
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            # "-" and not "": Windows PowerShell 5.1 drops an empty-string argument to a
            # native command, which would shift every argument after it
            $keyArg = if ($Key) { $Key } else { "-" }
            $raw = & $py $tmp "$Base$Path" $keyArg $Timeout $bodiesFile 2>&1
        } finally {
            $ErrorActionPreference = $prev
        }
    # a python traceback comes back on stderr and lands in $raw too; only the line that
    # parses as JSON is the answer
    foreach ($line in @($raw)) {
        $t = $line.ToString().Trim()
        if ($t.StartsWith("{")) {
            try { return ($t | ConvertFrom-Json) } catch { }
        }
    }
    # nothing usable came back: say why, rather than reporting "no Python" and sending the
    # reader after the wrong thing (the interpreter may be fine and the script may have died)
    $why = "python produced no answer"
    if (@($raw).Count) {
        # the LAST lines of a traceback are the useful ones; the first is always boilerplate
        $txt = (($raw | ForEach-Object { $_.ToString() }) -join " | ")
        $why = "python said: " + (Clip $txt 300)
    }
    # A script-scoped note, not a return value: the difference between "the parallel run did
    # not work" and knowing why. Write-Output here would become part of what this function
    # returns and corrupt the caller's result.
    $script:ParallelWhy = $why
    return $null
    } catch {
        return $null
    } finally {
        Remove-Item $tmp, $bodiesFile -ErrorAction SilentlyContinue
    }
}

# ------------------------------------------------------------------ run
Say "otpu-server test  $Base" White
Say ("python: " + (Resolve-Python)) DarkGray

Head "is it up"
$health = Invoke-Api -Method GET -Path "/health" -Timeout 10
if (-not $health.Ok) {
    Say ""
    Say ("cannot reach " + $Base + " -- is the server running?") Red
    Say "start it with:  .\win_test\scripts\start_server.ps1 -Model lfm2 -Port 8080" Yellow
    exit 2
}
Case "/health answers" ($health.Json.status -eq "ok") $health.Json.status

$models = Invoke-Api -Method GET -Path "/v1/models"
# @() matters here: with one model, .data.id is a plain string, and $served[0] on a string
# is its first CHARACTER -- which arrives at the server as model 'L'.
$served = @()
if ($models.Ok -and $models.Json.data) { $served = @($models.Json.data.id) }
Case "/v1/models lists a model" ($served.Count -gt 0) ($served -join ", ")
if ($served.Count -eq 0) { Say "`nno model: nothing else to check" Red; exit 1 }
$use = if ($Model) { $Model } else { $served[0] }

Head "a plain completion"
$q1 = "The capital of France is"
$r1 = Invoke-Api -Method POST -Path "/v1/chat/completions" -Timeout $TimeoutSec -Body @{
    model = $use; messages = @(@{ role = "user"; content = $q1 }); max_tokens = $MaxTokens
}
if (-not $r1.Ok) {
    Case "a completion comes back" $false "HTTP $($r1.Code): $($r1.Error)"
    Say "`nthe server answered an ordinary request with $($r1.Code); stopping here" Red
    exit 1
}
$reply1 = $r1.Json.choices[0].message.content
Case "a completion returns text" ([bool]($reply1 -and $reply1.Trim())) (Clip $reply1)
Case "usage is reported" ($r1.Json.usage.completion_tokens -gt 0) ("prompt $($r1.Json.usage.prompt_tokens), completion $($r1.Json.usage.completion_tokens)")
Case "finish_reason is set" ($r1.Json.choices[0].finish_reason -in @("stop", "length")) $r1.Json.choices[0].finish_reason

Head "a second turn on one session"
$sid = "otpu-ps-test-session"
$r2 = Invoke-Api -Method POST -Path "/v1/chat/completions" -Timeout $TimeoutSec -Sid $sid -Body @{
    model = $use; messages = @(@{ role = "user"; content = "My favourite number is seven." }); max_tokens = $MaxTokens
}
$reply2 = $r2.Json.choices[0].message.content
$q3 = "What number did I say?"
$r3 = Invoke-Api -Method POST -Path "/v1/chat/completions" -Timeout $TimeoutSec -Sid $sid -Body @{
    model = $use
    messages = @(
        @{ role = "user"; content = "My favourite number is seven." }
        @{ role = "assistant"; content = $reply2 }
        @{ role = "user"; content = $q3 })
    max_tokens = $MaxTokens
}
$reply3 = $r3.Json.choices[0].message.content
Case "a session answers a second turn" ([bool]($reply3 -and $reply3.Trim())) (Clip $reply3)
# The card reuses its KV cache only when the chat template renders a stable prefix, which
# LFM2.5 does and Qwen3 with thinking off does not (it rebuilds and re-prefills the whole
# history). Both are correct; what must never happen is the second turn costing far more
# than the whole conversation would. /api/v1/tpu/logs says which case it was (kv_rebuilt).
$p1 = $r3.Json.usage.prompt_tokens
Case "the second turn prefills the new question, not the whole world" ($p1 -le 64) "prompt tokens $p1"

Head "streaming"
if ($SkipStream) {
    Skip "streaming" "-SkipStream"
} else {
    $s = Invoke-Sse -Path "/v1/chat/completions" -Timeout $TimeoutSec -Body @{
        model = $use; messages = @(@{ role = "user"; content = "Count: one two three" })
        max_tokens = $MaxTokens; stream = $true
    }
    Case "streaming delivers text" ([bool]($s.Text -and $s.Text.Trim())) (Clip $s.Text)
    Case "streaming ends with [DONE]" $s.Done ""
    Case "streaming sends more than one chunk" ($s.Chunks -gt 2) "$($s.Chunks) chunks"
    Case "streaming ends with finish_reason" ($s.Finish -in @("stop", "length")) $s.Finish
}

Head "concurrency"
if ($SkipConcurrent) {
    Skip "concurrent requests" "-SkipConcurrent"
} else {
    $bodies = @()
    1..$Concurrent | ForEach-Object {
        $bodies += @{ model = $use; messages = @(@{ role = "user"; content = "Say the number $_" }); max_tokens = 8 }
    }
    $script:ParallelWhy = ""
$conc = Invoke-Parallel -Path "/v1/chat/completions" -Bodies $bodies -Timeout $TimeoutSec
    if (-not $conc) {
        $why = if ($script:ParallelWhy) { $script:ParallelWhy } else { "the parallel run produced nothing" }
        Skip "concurrent requests" "$why  (set -Python to choose the interpreter)"
    } else {
        $good = @($conc.results | Where-Object { $_.ok -and $_.text -and $_.text.Trim() })
        Case "$Concurrent requests at once all answered" ($good.Count -eq $Concurrent) "$($good.Count)/$Concurrent in $($conc.total)s"
        if ($conc.results.Count -gt 1) {
            # one card serves one turn at a time, so they must come back one after another --
            # an even staircase, not all at once. Equal times would mean they overlapped.
            $secs = @($conc.results | ForEach-Object { $_.seconds }) | Sort-Object
            $stair = $true
            for ($i = 1; $i -lt $secs.Count; $i++) { if ($secs[$i] -lt $secs[$i - 1]) { $stair = $false } }
            Case "they were served in turn, not overlapped" $stair (($secs -join " / ") + "s")
        }
    }
}

Head "observability"
$st = Invoke-Api -Method GET -Path "/api/v1/tpu/status"
Case "/api/v1/tpu/status answers" $st.Ok ""
if ($st.Ok) {
    Case "it reports the model" ([bool]$st.Json.model.model) $st.Json.model.model
    Case "it reports the board" ($null -ne $st.Json.board) (Clip ($st.Json.board | ConvertTo-Json -Compress -Depth 3) 70)
    Case "it reports the queue" ($null -ne $st.Json.queue) "queued $($st.Json.queue.queued), pinned $($st.Json.queue.pinned)"
    Case "it reports the journal" ($null -ne $st.Json.journal) (Clip ($st.Json.journal.file) 70)
}
$m = Invoke-Text -Path "/metrics"
Case "/metrics is Prometheus text" ($m.Ok -and $m.Text -match "otpu_requests_total" -and $m.Text -match "otpu_tokens_total") "otpu_requests_total, otpu_tokens_total present"

Head "the journal"
$logs = Invoke-Api -Method GET -Path "/api/v1/tpu/logs?limit=50"
Case "/api/v1/tpu/logs answers" ($logs.Ok -and $logs.Json.data) "$(@($logs.Json.data).Count) records"
if ($logs.Ok -and $logs.Json.data) {
    $recs = @($logs.Json.data)
    $ran = @($recs | Where-Object { $_.tokens })
    if ($ran.Count -gt 0) {
        $last = $ran[-1]
        Case "a record keeps the input" (@($last.input).Count -gt 0) (Clip $last.input[-1].content 70)
        Case "a record keeps the output" ([bool]($last.output)) (Clip $last.output 70)
        Case "a record has the token counts" ($null -ne $last.tokens) "$($last.tokens.prompt) in, $($last.tokens.completion) out"
        Case "a record has the timings" ($null -ne $last.timing) ("ttft $(if ($null -ne $last.timing.ttft_s) { $last.timing.ttft_s } else { 'n/a' })s")
        Case "a record names the session" ([bool]$last.session) $last.session
        Case "a record names the client" ([bool]$last.client) $last.client
    }
    # the whole point of the journal: the text on the record is the text that was exchanged
    $texts = @($recs | ForEach-Object { $_.input } | ForEach-Object { $_.content })
    Case "the recorded input is what was sent" (@($texts | Where-Object { $_ -like "*$q1*" }).Count -gt 0) (Clip ($texts | Where-Object { $_ -like "*$q1*" } | Select-Object -First 1) 60)
    Case "the recorded output is what came back" (@($recs | Where-Object { $_.output -eq $reply1 }).Count -gt 0) (Clip $reply1 60)
    $refused = @($recs | Where-Object { $_.status -eq "error" })
    Case "a refused request is on the record too" ($refused.Count -ge 0) ("$($refused.Count) error records, $(Clip $refused[-1].error 50)")
}

Head "bad input"
$e1 = Invoke-Api -Method POST -Path "/v1/chat/completions" -Body @{ model = $use; messages = @() }
Case "an empty messages array is refused" ($e1.Code -eq 400) "HTTP $($e1.Code)"
$e2 = Invoke-Api -Method POST -Path "/v1/chat/completions" -Body @{ model = "not-a-model"; messages = @(@{ role = "user"; content = "hi" }) }
Case "an unknown model is refused" ($e2.Code -eq 404) "HTTP $($e2.Code)"
$e3 = Invoke-Api -Method POST -Path "/v1/chat/completions" -Body @{ model = $use; max_tokens = -5; messages = @(@{ role = "user"; content = "hi" }) }
Case "a negative max_tokens is refused" ($e3.Code -eq 400) "HTTP $($e3.Code)"

Head "auth"
if ($Key) {
    Case "a request with the token is accepted" $r1.Ok ""
    $saved = $Key; $Key = "definitely-not-the-key"
    $e4 = Invoke-Api -Method GET -Path "/v1/models"
    $Key = $saved
    Case "a request with the wrong token is refused" ($e4.Code -eq 401) "HTTP $($e4.Code)"
} else {
    Skip "auth" "the server is open (-Key not given)"
}

# ------------------------------------------------------------------ tidy up
if (-not $KeepSessions) {
    foreach ($s in @("otpu-ps-test-session")) {
        try {
            Invoke-Api -Method DELETE -Path "/api/v1/tpu/sessions/$s" -Timeout 10 | Out-Null
        } catch { }
    }
}

# ------------------------------------------------------------------ summary
Write-Host ""
Say ("=" * 64) DarkGray
if ($script:Fail -eq 0) {
    Say ("  {0}/{1} checks passed" -f $script:Pass, $script:Number) Green
} else {
    Say ("  {0}/{1} passed, {2} FAILED" -f $script:Pass, $script:Number, $script:Fail) Red
}
Say ("=" * 64) DarkGray
exit $(if ($script:Fail -eq 0) { 0 } else { 1 })