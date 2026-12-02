# watch.ps1 - Windows 联调实时监视工具（PS 5.1 兼容）
#
# 用法:
#   . .\watch.ps1                                        # dot-source 加载函数
#   Watch-Command { python -m otpuwin devices }          # 每 2 秒盯设备枚举
#   Watch-Command { python -m otpuwin smi } -Interval 5  # 每 5 秒盯温度/ECC
#   Watch-Command { Get-Content build.log -Tail 15 } -Interval 10 -Log build_watch.log -MaxRuns 200
#
# 参数:
#   -Command  必填，要周期执行的命令块
#   -Interval 刷新间隔秒数，默认 2
#   -MaxRuns  执行次数上限，0 = 无限（默认）；回归/烤机设具体次数，跑完自动退出
#   -NoClear  不清屏，保留历史输出（回看"从哪一秒开始变的"；与 -Log 配合最好）
#   -Log      落盘路径（追加写）。每行带时间戳，事后可 grep
#   -Utf8     UTF-8 端到端：给子进程设 PYTHONIOENCODING=utf-8，同时把 [Console]::OutputEncoding
#             设成 UTF-8 来解码。默认不开 —— 管道下的 Python 用系统代码页（中文 Windows 是 cp936），
#             cp936 里有 █ 和 │ 但没有 ░，所以 smi 的进度条会降级成 #/-（不报错，见 smi.py 的
#             glyphs()）；要看到完整制表符就加 -Utf8。但它只对 Python 生效：不是 Python 的原生
#             程序（dir/findstr 之类，输出仍走 ANSI 代码页）会被按 UTF-8 解码而变乱码。
#
# 设计要点:
#   1. 监控命令失败不终止循环 —— 监控的对象经常暂时不可用（设备未枚举/驱动未绑定），
#      失败正是要观察的状态之一。异常被捕获并标注 [ERR]，退出码非 0 标注 [exit=N]。
#   2. Ctrl+C 走 finally —— 恢复光标并提示日志位置，不留烂摊子。
#   3. 每轮输出带毫秒级时间戳，多轮结果可精确对齐时间线。
function Watch-Command {
    param(
        [Parameter(Mandatory = $true, Position = 0)]
        [scriptblock]$Command,
        [int]$Interval = 2,
        [int]$MaxRuns = 0,
        [switch]$NoClear,
        [string]$Log = "",
        [switch]$Utf8
    )

    if ($Interval -lt 1) { $Interval = 1 }

    # UTF-8 end to end, opt-in: the child writes UTF-8 whatever its stdout is, and PowerShell
    # decodes the pipe as UTF-8. Restored in finally so the session is left as it was found.
    $oldOut = $null
    $oldPyio = $env:PYTHONIOENCODING
    $hadPyio = Test-Path Env:\PYTHONIOENCODING
    if ($Utf8) {
        $env:PYTHONIOENCODING = 'utf-8'
        try {
            $oldOut = [Console]::OutputEncoding
            [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        } catch { $oldOut = $null }        # no console (ISE): nothing to switch
    }

    $logWriter = $null
    if ($Log -ne "") {
        $dir = Split-Path -Parent $Log
        if ($dir -and -not (Test-Path $dir)) {
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
        }
        $logWriter = New-Object System.IO.StreamWriter($Log, $true, [System.Text.Encoding]::UTF8)
    }

    function Write-Obs([string]$line, [consolecolor]$color = 'Default') {
        $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff'
        $text = "[$stamp] $line"
        Write-Host $text -ForegroundColor $color
        if ($null -ne $logWriter) {
            $logWriter.WriteLine($text)
            $logWriter.Flush()
        }
    }

    try {
        $run = 0
        while ($true) {
            $run++
            if (-not $NoClear) { Clear-Host }
            Write-Obs ("=" * 62) 'DarkCyan'
            Write-Obs ("第 $run 轮" + $(if ($MaxRuns -gt 0) { " / $MaxRuns" } else { "（Ctrl+C 退出）" }) + "，每 $Interval 秒刷新") 'Cyan'

            $exitNote = ""
            try {
                & $Command 2>&1 | Tee-Object -Variable lastOut | ForEach-Object { Write-Host $_ }
                if ($null -ne $logWriter -and $lastOut) {
                    $lastOut | ForEach-Object { $logWriter.WriteLine("    $_") }
                    $logWriter.Flush()
                }
                if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
                    $exitNote = "exit=$LASTEXITCODE"
                }
            } catch {
                $exitNote = "ERR: $($_.Exception.Message)"
                Write-Host $_.Exception.Message -ForegroundColor Red
            }

            if ($exitNote -ne "") {
                Write-Obs "上轮状态: $exitNote（继续监控）" 'Yellow'
            } else {
                Write-Obs "上轮状态: OK" 'Green'
            }

            if ($MaxRuns -gt 0 -and $run -ge $MaxRuns) {
                Write-Obs "已完成 $MaxRuns 轮，退出" 'Cyan'
                break
            }
            Start-Sleep -Seconds $Interval
        }
    } finally {
        if ($Utf8) {
            if ($hadPyio) { $env:PYTHONIOENCODING = $oldPyio }
            else { Remove-Item Env:\PYTHONIOENCODING -ErrorAction SilentlyContinue }
            if ($null -ne $oldOut) { try { [Console]::OutputEncoding = $oldOut } catch { } }
        }
        if ($null -ne $logWriter) {
            $logWriter.Close()
            Write-Host ""
            Write-Host "日志已保存: $Log" -ForegroundColor Cyan
        }
    }
}
