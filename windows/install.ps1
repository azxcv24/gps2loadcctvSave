# gps2cctv 윈도우 설치 스크립트. 같은 폴더의 install.bat 을 더블클릭하면 실행됩니다.
#   Python·ffmpeg 설치(winget) → 프로그램 설치(.venv) → API 키 설정·점검 → 방화벽 → 자동 실행
# 여러 번 실행해도 됩니다(이미 된 단계는 건너뜀).
param(
    [string]$ApiKey = "",
    [switch]$Unattended
)

$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $Root
$Port = 5055
$PyExe = $null
$PyArgs = @()

function Say([string]$Text) { Write-Host $Text }
function Step([string]$Text) {
    Write-Host ""
    Write-Host "== $Text ==" -ForegroundColor Cyan
}
function Fail([string]$Text) {
    Write-Host ""
    Write-Host "[실패] $Text" -ForegroundColor Red
    exit 1
}
function Ask-YesNo([string]$Question) {
    if ($Unattended) { return $false }
    $answer = Read-Host "$Question (Y/N)"
    return ($answer.Trim() -match '^(y|yes|ㅛ)$')
}
function Refresh-Path {
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machine;$user"
}
function Has-Command([string]$Name) {
    return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
}
function Winget-Install([string]$Id) {
    if (-not (Has-Command "winget")) { return $false }
    winget install -e --id $Id --accept-source-agreements --accept-package-agreements | Out-Host
    Refresh-Path
    return $true
}
function Find-Python {
    # Microsoft Store 의 가짜 python.exe 를 피하려고 py 런처를 먼저 쓴다.
    $check = "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
    if (Has-Command "py") {
        & py -3 -c $check *> $null
        if ($LASTEXITCODE -eq 0) {
            $script:PyExe = "py"
            $script:PyArgs = @("-3")
            return
        }
    }
    if (Has-Command "python") {
        & python -c $check *> $null
        if ($LASTEXITCODE -eq 0) {
            $script:PyExe = "python"
            $script:PyArgs = @()
        }
    }
}

Write-Host "gps2cctv 설치를 시작합니다. 폴더: $Root"

Step "1/5 Python"
Find-Python
if (-not $PyExe) {
    Say "Python 3.11 이상이 없어 설치합니다. 확인 창이 뜨면 '예'를 누르세요."
    if (-not (Winget-Install "Python.Python.3.12")) {
        Fail ("winget 이 없습니다. https://www.python.org/downloads/ 에서 Python 을 설치한 뒤 " +
            "(첫 화면에서 'Add python.exe to PATH' 체크) install.bat 을 다시 실행하세요.")
    }
    Find-Python
    if (-not $PyExe) {
        Fail "Python 을 설치했지만 아직 인식되지 않습니다. 이 창을 닫고 install.bat 을 다시 실행하세요."
    }
}
Say ("Python: " + (& $PyExe @PyArgs --version 2>&1))

Step "2/5 ffmpeg (보기 쉬운 mp4 사본을 만들 때 필요)"
if (Has-Command "ffmpeg") {
    Say "ffmpeg: 있음"
} elseif (Winget-Install "Gyan.FFmpeg") {
    if (Has-Command "ffmpeg") { Say "ffmpeg: 설치함" }
    else { Say "[주의] ffmpeg 을 설치했지만 이 창에서는 아직 안 보입니다. 다음 실행부터 인식됩니다." }
} else {
    Say "[주의] winget 이 없어 ffmpeg 을 설치하지 못했습니다. 원본 영상(.ts)은 저장되지만 mp4 사본은 만들지 못합니다."
}

Step "3/5 프로그램 설치"
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    & $PyExe @PyArgs -m venv .venv
    if ($LASTEXITCODE -ne 0) { Fail "가상환경(.venv)을 만들지 못했습니다." }
}
& ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --quiet -e .
if ($LASTEXITCODE -ne 0) { Fail "프로그램을 설치하지 못했습니다. 인터넷 연결을 확인하고 install.bat 을 다시 실행하세요." }
$Gps = Join-Path $Root ".venv\Scripts\gps2cctv.exe"
Say "설치함: $Gps"

Step "4/5 설정 (ITS API 키)"
$env:PYTHONUTF8 = "1"
if ($Unattended) {
    "$ApiKey`n`n" | & $Gps setup
} else {
    & $Gps setup
}
if (-not (Test-Path "config.toml")) { Fail "설정 파일(config.toml)이 만들어지지 않았습니다. install.bat 을 다시 실행하세요." }

Step "5/5 방화벽·자동 실행"
if (Get-NetFirewallRule -DisplayName "gps2cctv" -ErrorAction SilentlyContinue) {
    Say "방화벽: $Port 포트가 이미 열려 있음"
} else {
    Say "휴대폰이 이 PC로 위치를 보낼 수 있게 방화벽에서 $Port 포트를 엽니다."
    Say "'이 앱이 디바이스를 변경할 수 있도록 허용하시겠어요?' 창이 뜨면 '예'를 누르세요."
    $rule = "New-NetFirewallRule -DisplayName 'gps2cctv' -Direction Inbound -Protocol TCP " +
        "-LocalPort $Port -Action Allow -Profile Any | Out-Null"
    try {
        Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden `
            -ArgumentList "-NoProfile", "-Command", $rule
    } catch {
        Say "[주의] 관리자 확인이 거부되어 방화벽을 열지 못했습니다."
    }
    if (Get-NetFirewallRule -DisplayName "gps2cctv" -ErrorAction SilentlyContinue) {
        Say "방화벽: $Port 포트를 열었음"
    } else {
        Say "[주의] 방화벽을 열지 못했습니다. 휴대폰 위치가 안 들어오면 install.bat 을 다시 실행하세요."
    }
}

if (Ask-YesNo "윈도우에 로그인하면 자동으로 켜지게 할까요?") {
    $startup = [Environment]::GetFolderPath("Startup")
    $shell = New-Object -ComObject WScript.Shell
    $link = $shell.CreateShortcut((Join-Path $startup "gps2cctv.lnk"))
    $link.TargetPath = Join-Path $Root "windows\start.bat"
    $link.WorkingDirectory = $Root
    $link.WindowStyle = 7
    $link.Save()
    Say "자동 실행: 등록함 (끄려면 시작프로그램 폴더의 gps2cctv 바로가기를 지우세요)"
}
if (Ask-YesNo "전원이 연결돼 있을 때 PC가 절전 모드로 들어가지 않게 할까요? (절전 중에는 녹화가 멈춥니다)") {
    powercfg /change standby-timeout-ac 0
    Say "절전: 전원 연결 중에는 절전하지 않음"
}

Write-Host ""
Write-Host "설치가 끝났습니다." -ForegroundColor Green
Say "- 실행: windows\start.bat 더블클릭 (검은 창을 닫으면 멈춥니다)"
Say "- 다시 점검: windows\check.bat"
Say "- 저장된 영상: $Root\data\clips"
Say "- 휴대폰 Traccar 앱에는 위 점검 결과의 '서버 주소'와 '기기 식별자'를 넣고 전송 간격을 1~5초로 맞추세요."
if (Ask-YesNo "지금 실행할까요?") {
    Start-Process -FilePath (Join-Path $Root "windows\start.bat") -WorkingDirectory $Root
}
exit 0
