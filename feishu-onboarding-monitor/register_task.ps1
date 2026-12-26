#requires -Version 5.1
<#
.SYNOPSIS
    注册 / 查看 / 删除“飞书入职列表每日提醒”的 Windows 计划任务（当前用户，无需管理员权限）。

.DESCRIPTION
    默认（-Mode local）注册每天运行 local_monitor.py 的任务：读取本地导出的 xlsx/csv 入职名单，
    提前 1 天提醒明天入职的人，并每天提醒本周入职人数和名单。
    -Mode auto 注册 auto_fetch.py：先用本机 Edge 登录态自动从飞书在线表格导出 xlsx，再调用本地提醒。
    auto 模式默认任务名 FeishuOnboardingMonitorAuto、默认 08:30；local/api 模式默认任务名 FeishuOnboardingMonitor、默认 09:00。
    -Mode api 则注册 monitor.py（用飞书应用凭证直接读在线文档）。
    任务只在当前用户登录时运行（Interactive），因此桌面通知能显示在当前桌面。

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Mode auto
    powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Mode local -RunAt 09:00
    powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Mode api -RunAt 09:00
    powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -RunNow
    powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Status
    powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Unregister
#>
[CmdletBinding()]
param(
    [string]$TaskName = "",
    [ValidateSet("local", "api", "auto")]
    [string]$Mode = "local",
    [string]$RunAt = "",
    [string]$ConfigPath = "",
    [string]$PythonExe = "",
    [string]$ExtraArgs = "",
    [switch]$Unregister,
    [switch]$RunNow,
    [switch]$Status
)

$ErrorActionPreference = 'Stop'
if (-not $TaskName) {
    $TaskName = if ($Mode -eq 'auto') { 'FeishuOnboardingMonitorAuto' } else { 'FeishuOnboardingMonitor' }
}
if (-not $RunAt) {
    $RunAt = if ($Mode -eq 'auto') { '08:30' } else { '09:00' }
}
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if ($Mode -eq 'local') {
    $Monitor = Join-Path $ScriptDir 'local_monitor.py'
    $DefaultConfigName = 'local_config.json'
    $LogName = 'logs\local_monitor.log'
} elseif ($Mode -eq 'auto') {
    $Monitor = Join-Path $ScriptDir 'auto_fetch.py'
    $DefaultConfigName = 'online_config.json'
    $LogName = 'logs\auto_fetch.log'
} else {
    $Monitor = Join-Path $ScriptDir 'monitor.py'
    $DefaultConfigName = 'config.json'
    $LogName = 'logs\monitor.log'
}
if (-not $ConfigPath) { $ConfigPath = Join-Path $ScriptDir $DefaultConfigName }
$ConfigPath = [System.IO.Path]::GetFullPath($ConfigPath)

function Get-ExistingTask {
    Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
}

function Show-TaskStatus {
    $task = Get-ExistingTask
    if (-not $task) {
        Write-Host "计划任务 [$TaskName] 尚未注册。" -ForegroundColor Yellow
        return
    }
    $info = Get-ScheduledTaskInfo -TaskName $TaskName
    Write-Host "计划任务已注册：[$TaskName]" -ForegroundColor Green
    Write-Host ("  执行程序：" + $task.Actions[0].Execute + " " + $task.Actions[0].Arguments)
    Write-Host ("  触发时间：每天 " + $task.Triggers[0].StartBoundary.Substring(11, 5))
    Write-Host ("  上次运行：" + $info.LastRunTime + "  结果代码：" + $info.LastTaskResult)
    Write-Host ("  下次运行：" + $info.NextRunTime)
}

if ($Unregister) {
    $task = Get-ExistingTask
    if (-not $task) {
        Write-Host "计划任务 [$TaskName] 不存在，无需删除。" -ForegroundColor Yellow
        return
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "已删除计划任务 [$TaskName]。" -ForegroundColor Green
    return
}

if ($Status) {
    Show-TaskStatus
    return
}

if (-not (Test-Path -LiteralPath $Monitor)) {
    throw "找不到 $Monitor"
}

# 解析时间（HH:mm）
try {
    $time = [datetime]::ParseExact($RunAt, 'HH:mm', [System.Globalization.CultureInfo]::InvariantCulture)
} catch {
    throw "RunAt 格式不正确：'$RunAt'，应为 24 小时制 HH:mm，例如 09:00 或 18:30"
}

if ($RunNow) {
    $task = Get-ExistingTask
    if (-not $task) {
        throw "计划任务 [$TaskName] 尚未注册，请先不带 -RunNow 运行本脚本完成注册。"
    }
    Start-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 6
    Show-TaskStatus
    return
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    if ($Mode -eq 'local') {
        throw "找不到配置文件 $ConfigPath 。请先把 local_config.example.json 复制为 local_config.json，并填写本地名单路径/下载目录。"
    } elseif ($Mode -eq 'auto') {
        throw "找不到在线导出配置 $ConfigPath 。请先运行：python auto_fetch.py --setup --url `"你的飞书在线表格链接`""
    } else {
        throw "找不到配置文件 $ConfigPath 。请先把 config.example.json 复制为 config.json 并填写文档链接与飞书应用凭证。"
    }
}

if ($Mode -eq 'auto') {
    try {
        $onlineCfg = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        throw "在线导出配置 $ConfigPath 不是合法 JSON：$($_.Exception.Message)"
    }
    if (-not $onlineCfg.doc_url) {
        throw "在线导出配置 $ConfigPath 里的 doc_url 为空。请先运行：python auto_fetch.py --setup --url `"你的飞书在线表格链接`" 完成配置和登录。"
    }
}

# 定位 Python
if (-not $PythonExe) {
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { $cmd = Get-Command python -ErrorAction SilentlyContinue }
    if (-not $cmd) {
        throw "在 PATH 中找不到 python，请先安装 Python 3.9+，或用 -PythonExe 指定 python.exe 的完整路径。"
    }
    $PythonExe = $cmd.Source
    # 如果 PATH 里是应用商店别名 / 转接器（如 WindowsApps\python.exe），解析成真实解释器路径，计划任务里更可靠
    try {
        $resolved = & $PythonExe -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $resolved) {
            $real = @($resolved)[0].Trim()
            if ($real -and (Test-Path -LiteralPath $real)) { $PythonExe = $real }
        }
    } catch { }
}
if (-not (Test-Path -LiteralPath $PythonExe)) {
    throw "找不到 Python 可执行文件：$PythonExe"
}

# 优先使用同目录下的 pythonw.exe（无黑窗口）
$exe = $PythonExe
$pythonw = Join-Path (Split-Path -Parent $PythonExe) 'pythonw.exe'
if (Test-Path -LiteralPath $pythonw) { $exe = $pythonw }

$arguments = '"{0}" --config "{1}"' -f $Monitor, $ConfigPath
if ($Mode -eq 'auto' -and -not $ExtraArgs) { $ExtraArgs = '--verbose' }
if ($ExtraArgs) { $arguments = $arguments + ' ' + $ExtraArgs }
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$limitMinutes = if ($Mode -eq 'auto') { 15 } else { 10 }

try {
    $action = New-ScheduledTaskAction -Execute $exe -Argument $arguments -WorkingDirectory $ScriptDir
    $trigger = New-ScheduledTaskTrigger -Daily -At $time
    $settings = New-ScheduledTaskSettingsSet `
        -StartWhenAvailable `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Minutes $limitMinutes) `
        -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

    $taskDescription = if ($Mode -eq 'local') {
        "每天读取本地导出的飞书入职名单，提前 1 天提醒明日入职，并每日提醒本周入职人数和名单"
    } elseif ($Mode -eq 'auto') {
        "每天用本机浏览器登录态自动导出飞书在线入职名单，提前 1 天提醒明日入职，并每日提醒本周入职人数和名单"
    } else {
        "每天读取飞书入职列表，发现新增记录或今日入职人员时推送到桌面/飞书群机器人"
    }
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
        -Description $taskDescription -Force | Out-Null
} catch {
    $msg = $_.Exception.Message
    $hint = "注册计划任务失败：$msg`n可能原因：当前环境不允许访问 Windows 任务计划程序（例如受限的容器/沙箱，或公司策略限制）。请在普通 Windows 桌面会话中重新运行本脚本；如确实无法创建计划任务，可在任务计划程序图形界面手动新建一个每天运行以下命令的任务：`n  程序：$exe`n  参数：$arguments`n  起始于：$ScriptDir"
    throw $hint
}

Write-Host "计划任务注册成功！" -ForegroundColor Green
Show-TaskStatus
Write-Host ""
Write-Host "提示：" -ForegroundColor Cyan
    Write-Host "  - 当前模式：$Mode（自动导出模式'auto'/本地导出文件模式'local'/飞书应用凭证模式'api'）"
Write-Host "  - 任务每天 $RunAt 以当前用户（$user）身份运行；仅在登录状态下运行，未登录时会在下次登录后补跑一次。"
Write-Host "  - 立即试跑：powershell -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -RunNow"
Write-Host "  - 查看状态：powershell -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Status"
Write-Host "  - 删除任务：powershell -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Unregister"
Write-Host "  - 查看运行日志：$ScriptDir\$LogName"
