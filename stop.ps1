# Остановка «Купить дешевле»: процессы по pid-файлам + свой Edge из edge.pid.
$ErrorActionPreference = "Continue"
$Project = $PSScriptRoot

function Stop-One($pidName) {
    $PidFile = Join-Path $Project $pidName
    if (Test-Path $PidFile) {
        $old = Get-Content $PidFile -ErrorAction SilentlyContinue
        if ($old) {
            & taskkill.exe /PID ([int]$old) /T /F 2>$null | Out-Null
            "Остановлен $pidName (PID $old)"
        }
        Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
    } else {
        "pid-файл $pidName не найден"
    }
}

Stop-One "bot.pid"
Stop-One "relay.pid"          # релей: taskkill /T закроет и его Edge
Stop-One "token_daemon.pid"   # сам демон при SIGTERM закрывает свой Edge
# добить Edge, если остался осиротевшим
$EdgePid = Join-Path $Project "edge.pid"
if (Test-Path $EdgePid) {
    $ep = Get-Content $EdgePid -ErrorAction SilentlyContinue
    if ($ep) {
        & taskkill.exe /PID ([int]$ep) /T /F 2>$null | Out-Null
        "Закрыт Edge (PID $ep)"
    }
    Remove-Item $EdgePid -Force -ErrorAction SilentlyContinue
}
