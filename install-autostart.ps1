$ErrorActionPreference = "Stop"
$Project = $PSScriptRoot
if (-not $Project) { $Project = Split-Path -Parent $MyInvocation.MyCommand.Path }
$RunScript = Join-Path $Project "run.ps1"
$TaskName = "KuplDeshevoBot"

if (-not (Test-Path $RunScript)) { throw "Не найден run.ps1: $RunScript" }
if (-not (Test-Path (Join-Path $Project ".env"))) { throw "Не найден .env" }

[Console]::OutputEncoding = [Text.Encoding]::UTF8
Write-Host "Устанавливаю автозапуск при входе в Windows для бота «Купи дешевле»..."

$arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$RunScript`""
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $arguments -WorkingDirectory $Project
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Days 3650) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Description "Телеграм-бот Купи дешевле (wb-бот), запуск run.ps1 при входе" -Force | Out-Null
Write-Host "Задача '$TaskName' установлена." -ForegroundColor Green
Write-Host "Проверить: Get-ScheduledTask -TaskName '$TaskName'"
