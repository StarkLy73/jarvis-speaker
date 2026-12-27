# Установка окружения и автозапуска JARVIS Laptop (Windows, PowerShell).
# Запуск:  powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1
param(
    [string]$Name = ""
)

$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Venv = Join-Path $Here ".venv"
$Py = Join-Path $Venv "Scripts\python.exe"
$PyW = Join-Path $Venv "Scripts\pythonw.exe"

if (-not (Test-Path $Py)) {
    $hasPy = Get-Command py -ErrorAction SilentlyContinue
    if ($hasPy) {
        & py -3 -m venv $Venv
    } else {
        & python -m venv $Venv
    }
}
if (-not (Test-Path $Py)) { throw "Не удалось создать окружение Python в $Venv" }

Write-Host "Ставлю зависимости (один раз)..."
& $Py -m pip install --disable-pip-version-check -q -r (Join-Path $Here "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install завершился с ошибкой" }

$ProfileDir = Join-Path $env:LOCALAPPDATA "jarvis-laptop"
New-Item -ItemType Directory -Force $ProfileDir | Out-Null
$Cfg = Join-Path $ProfileDir "config.toml"
if (-not (Test-Path $Cfg)) {
    Copy-Item (Join-Path $Here "laptop.example.toml") $Cfg
    Write-Host "Создан $Cfg — впишите cloud_url, если нужен доступ через роутер."
}

# Ярлык в автозагрузку: pythonw без окна, рабочий каталог = laptop/
$Shell = New-Object -ComObject WScript.Shell
$Startup = [Environment]::GetFolderPath("Startup")
$LnkPath = Join-Path $Startup "JARVIS Laptop.lnk"
$Lnk = $Shell.CreateShortcut($LnkPath)
$Lnk.TargetPath = $PyW
$Lnk.Arguments = if ($Name) { "-m jarvis_laptop --name `"$Name`"" } else { "-m jarvis_laptop" }
$Lnk.WorkingDirectory = $Here
$Lnk.WindowStyle = 7
$Lnk.Description = "JARVIS Laptop — голосовой ассистент в фоне"
$Lnk.Save()
Write-Host "Автозапуск: $LnkPath"

# Ярлык на рабочем столе для запуска (если ещё нет)
$Desktop = [Environment]::GetFolderPath("Desktop")
$DeskLnk = Join-Path $Desktop "JARVIS Laptop.lnk"
if (-not (Test-Path $DeskLnk)) {
    $L2 = $Shell.CreateShortcut($DeskLnk)
    $L2.TargetPath = $PyW
    $L2.Arguments = if ($Name) { "-m jarvis_laptop --name `"$Name`"" } else { "-m jarvis_laptop" }
    $L2.WorkingDirectory = $Here
    $L2.WindowStyle = 7
    $L2.Description = "JARVIS Laptop — запустить в фоне"
    $L2.Save()
}

# Проверка: модуль импортируется и модель кодового слова находится
Push-Location $Here
try {
    & $Py -m jarvis_laptop --version
    if ($LASTEXITCODE -ne 0) { throw "jarvis_laptop не запускается" }
} finally {
    Pop-Location
}
Write-Host "Готово. Запуск: $Here\start-jarvis-laptop.bat или ярлык «JARVIS Laptop». Остановка: stop-jarvis-laptop.bat."
