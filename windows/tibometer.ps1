[CmdletBinding()]
param(
    [Parameter(Position=0,Mandatory=$true)]
    [ValidateSet('install','start','stop','status','uninstall','backfill')]
    [string]$Action,
    [string]$Python
)
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = 'Tibometer-' + $identity.User.Value
$dataDir = Join-Path $env:LOCALAPPDATA 'Tibometer'
$appDir = Join-Path $dataDir 'app'
$marker = Join-Path $dataDir 'stop.request'
$files = 'collector.py','events.py','streams.py','quota.py','schema.sql','exchange.py','export_v1.py'
$entry = Join-Path $appDir 'collector.py'
$task = Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue
if ($task -and $task.Description -ne 'Tibometer local Codex usage collector') {
    throw 'Task name already in use'
}
if (-not $Python) {
    if ($task) {
        $Python = Join-Path (Split-Path $task.Actions[0].Execute) 'python.exe'
    } else {
        $Python = Join-Path $HOME '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
    }
}

function Stop-Tibometer {
    if (-not $task) { return }
    if ((Get-ScheduledTask -TaskName $name -TaskPath '\').State -eq 'Running') {
        New-Item -ItemType File -Path $marker -Force | Out-Null
        for ($i=0; $i -lt 50; $i++) {
            Start-Sleep -Seconds 1
            if ((Get-ScheduledTask -TaskName $name -TaskPath '\').State -ne 'Running') { return }
        }
        Stop-ScheduledTask -TaskName $name -TaskPath '\'
    }
}

function Start-Tibometer {
    if ((Get-ScheduledTask -TaskName $name -TaskPath '\').State -eq 'Running') {
        Write-Output 'Tibometer already running'
        return
    }
    if (Test-Path -LiteralPath $marker) { Remove-Item -LiteralPath $marker }
    Start-ScheduledTask -TaskName $name -TaskPath '\'
    Start-Sleep -Seconds 3
    $running = Get-ScheduledTask -TaskName $name -TaskPath '\'
    if ($running.State -ne 'Running') { throw 'Collector did not stay running. Check status.' }
    Write-Output 'Tibometer running'
}

switch ($Action) {
    'install' {
        $Python = (Resolve-Path -LiteralPath $Python).Path
        $pythonw = Join-Path (Split-Path $Python) 'pythonw.exe'
        if (-not (Test-Path -LiteralPath $pythonw)) { throw 'pythonw.exe required' }
        Push-Location -LiteralPath $PSScriptRoot
        try {
            & $Python -B -c "import sys, sqlite3, streams; assert sys.version_info >= (3,11); streams.library() if sys.version_info < (3,14) else __import__('compression.zstd')"
            if ($LASTEXITCODE) { throw 'Python or Zstandard unavailable' }
        } finally { Pop-Location }
        Stop-Tibometer
        New-Item -ItemType Directory -Force -Path $appDir | Out-Null
        foreach ($file in $files) {
            Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $appDir -Force
        }
        $run = New-ScheduledTaskAction -Execute $pythonw -WorkingDirectory $appDir -Argument ('-B -X utf8 "' + $entry + '" serve')
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
        $principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -Hidden -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
        Register-ScheduledTask -TaskName $name -TaskPath '\' -Description 'Tibometer local Codex usage collector' -Action $run -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
        Start-Tibometer
    }
    'start' { Start-Tibometer }
    'stop' { Stop-Tibometer }
    'status' {
        if ($task) {
            $info = Get-ScheduledTaskInfo -TaskName $name -TaskPath '\'
            Write-Output "Task $($task.State) result=$($info.LastTaskResult)"
        } else { Write-Output 'Task not installed' }
        & $Python -B -X utf8 (Join-Path $PSScriptRoot 'collector.py') status
        if ($LASTEXITCODE) { throw 'Status failed' }
    }
    'backfill' {
        & $Python -B -X utf8 (Join-Path $PSScriptRoot 'collector.py') backfill
        if ($LASTEXITCODE) { throw 'Backfill incomplete. Check status.' }
    }
    'uninstall' {
        Stop-Tibometer
        if ($task) {
            Unregister-ScheduledTask -TaskName $name -TaskPath '\' -Confirm:$false
        }
        foreach ($file in $files) {
            $path = Join-Path $appDir $file
            if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path }
        }
        Write-Output 'Tibometer task removed. Database retained.'
    }
}
