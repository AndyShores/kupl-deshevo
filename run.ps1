# Запуск «Купить дешевле»: два процесса (token_daemon + bot) через pythonw из общего venv.
$ErrorActionPreference = "Stop"
$Project = $PSScriptRoot
$Python = Join-Path $Project "..\opencode-telegram-bot\.venv\Scripts\pythonw.exe"
$Python = (Resolve-Path $Python).Path

function Start-One($script, $pidName, $logName) {
    $PidFile = Join-Path $Project $pidName
    if (Test-Path $PidFile) {
        $old = Get-Content $PidFile -ErrorAction SilentlyContinue
        if ($old) {
            $proc = Get-Process -Id ([int]$old) -ErrorAction SilentlyContinue
            if ($proc) { "$pidName уже работает, PID $old"; return }
        }
    }
    # лог-файл держит сам процесс; здесь только старт
    Start-Process -FilePath $Python -ArgumentList @($script) -WorkingDirectory $Project -WindowStyle Hidden
    Start-Sleep -Seconds 2
    if (Test-Path $PidFile) { "${pidName}: запущен, PID $(Get-Content $PidFile)" }
    else { "${pidName}: запущен, pid-файл ещё не создан (см. $logName)" }
}

Start-One "relay.py" "relay.pid" "relay.log"
Start-One "token_daemon.py" "token_daemon.pid" "token_daemon.log"
Start-One "bot.py" "bot.pid" "bot.log"
