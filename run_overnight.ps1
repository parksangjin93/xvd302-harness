<#
XVD302 하네스 반복 실행.

  .\run_overnight.ps1                 # 내일(또는 오늘) 08:00 까지 반복
  .\run_overnight.ps1 -Until 07:30    # 끝낼 시각 지정
  .\run_overnight.ps1 -Until "2026-11-27 08:00"

- xvd 하네스가 이미 돌고 있으면(결과 폴더의 로그가 5분 안에 갱신됨) 끝날 때까지 기다렸다가 시작한다. crx 하네스는 상관없다.
- 새 회차는 (끝낼 시각 - MarginMin) 까지만 시작한다. 한 회차가 약 77분이라 기본 80분.
- 회차 전에 adb 에 6대가 붙는지 최대 10분 기다린다. 안 붙으면 빠진 기기가 있는 그룹을 콜드부트해서 살린 뒤
  계속한다(tools\recover_missing.py, 같은 그룹의 정상 기기도 같이 꺼진다). 복구가 2회 연속 실패하면 멈춘다
  (PC USB 멈춤 등 전원으로 안 풀리는 경우).
- 멈추려면 Ctrl+C. 돌던 회차의 전원은 하네스가 켜 놓고 끝내지만, 도중에 끊으면 설정 원복이 안 됐을 수 있다.
  (다음 실행 때 하네스가 남은 백업을 보고 복원한다.)
- 기록: artifacts\_runs\overnight_<시작시각>\overnight.log, run_NN.out
        회차별 표는 artifacts\_runs\<시각>\summary_all.txt
#>
param(
    [string]$Until = "08:00",
    [int]$MarginMin = 80,
    [int]$NeedDevices = 6,
    [int]$MaxRecoverFails = 2
)

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$end = Get-Date $Until
if ($end -le (Get-Date)) { $end = $end.AddDays(1) }      # 시각만 줬고 이미 지났으면 내일
$lastStart = $end.AddMinutes(-$MarginMin)

$dir = Join-Path $root ("artifacts\_runs\overnight_" + (Get-Date -Format "yyyyMMdd_HHmm"))
New-Item -ItemType Directory -Force $dir | Out-Null
$log = Join-Path $dir "overnight.log"
function Write-Log($m) {
    $line = "$(Get-Date -Format 'MM-dd HH:mm:ss') $m"
    Write-Host $line
    $line | Out-File -Append -Encoding utf8 $log
}
function Test-HarnessRunning {
    # xvd 하네스가 도는 중인지를 결과 폴더의 로그 갱신 시각으로 본다.
    # 프로세스 이름(run_all.py / run_group.py)으로 보면 같은 PC 에서 도는 crx 하네스도 걸려서, crx 가 끝날 때까지
    # 시작을 못 했다(2026-11-25: 18:50 에 걸었는데 20:23 에 시작).
    # 5분으로 잡은 이유: ACC 를 150초 끊는 TC 에서는 6대가 모두 꺼져 로그가 한동안 안 쌓인다.
    $latest = Get-ChildItem (Join-Path $root "artifacts\xvd_*\*\syslog.log") -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime | Select-Object -Last 1
    if (-not $latest) { return $false }
    return ((Get-Date) - $latest.LastWriteTime).TotalSeconds -lt 300
}
Write-Log "끝낼 시각 $($end.ToString('MM-dd HH:mm')), 마지막 회차 시작 한도 $($lastStart.ToString('MM-dd HH:mm'))"

if (Test-HarnessRunning) {
    Write-Log "이미 도는 하네스가 있어서 끝날 때까지 기다린다"
    while (Test-HarnessRunning) { Start-Sleep 20 }
    Write-Log "앞선 실행 종료"
    Start-Sleep 60
}

$i = 0
$recoverFails = 0
while ((Get-Date) -lt $lastStart) {
    $n = 0
    for ($w = 0; $w -lt 40; $w++) {
        $n = @(adb devices | Select-String "\tdevice$").Count
        if ($n -ge $NeedDevices) { break }
        Start-Sleep 15
    }
    if ($n -lt $NeedDevices) {
        # 2026-12-07: 멈추지 않고 빠진 기기가 있는 그룹을 콜드부트해서 살린다(tools\recover_missing.py).
        # 12/05 03:51 에 #2 한 대의 adb 가 죽어 여기서 멈췄고 주말 이틀을 못 돌았다.
        if ($recoverFails -ge $MaxRecoverFails) {
            Write-Log "중단: adb $n/$NeedDevices 대 (콜드부트 복구 $recoverFails 회 연속 실패)"; break
        }
        Write-Log "adb $n/$NeedDevices 대 (10분 기다려도 안 붙음) - 빠진 그룹 콜드부트 복구"
        python tools\recover_missing.py 2>&1 | ForEach-Object { Write-Log "  $_" }
        if ($LASTEXITCODE -eq 0) { $recoverFails = 0; Start-Sleep 60 } else { $recoverFails++ }
        continue
    }
    $recoverFails = 0

    $i++
    $out = Join-Path $dir ("run_{0:d2}.out" -f $i)
    Write-Log "회차 $i 시작"
    python run_all.py --yes 2>&1 | Tee-Object -FilePath $out
    Write-Log "회차 $i 종료 (exit=$LASTEXITCODE)"
    Start-Sleep 90
}
Write-Log "반복 종료 (총 $i 회)"

