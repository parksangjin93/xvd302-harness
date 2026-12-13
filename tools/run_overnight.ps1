# 2026-11-23 밤샘 반복 실행 (사용자 요청: 내일 08:00 까지 계속 돌리고, 수정은 08:00 에).
#   - run_all.py --yes 를 4대 설정으로 끝나는 대로 다시 돌린다. 한 회차 약 1시간.
#   - $LastStart 이후에는 새 회차를 시작하지 않는다(마지막 회차가 08:00 전후로 끝나게).
#   - artifacts\_overnight\STOP 파일이 있으면 지금 회차까지만 돌고 멈춘다.
#   - 하네스/시트/설정은 고치지 않는다. 실행만 한다.
#   - 마지막 회차가 끝나면 GUARD_MODE_TIMEOUT 86400 -> 0 (사용자 요청 "다 돌린 뒤 0 으로"), NAND·SD, 백업 .bak_gmt0_20261124.
param(
    [string]$DutConfig = "config\duts.yaml",   # 2026-11-24 재배선 후 6대. 옛 artifacts\duts_4units.yaml 은 옛 배선이라 이름 바꿔 막음
    [datetime]$LastStart = (Get-Date "2026-11-24 07:00"),
    [string]$Devices = "0011280,0011389,0013567,0010506,0011868,0014540",
    [string]$WaitForRun = ""      # 이미 돌고 있는 실행(artifacts\_runs\<이름>) 이 끝날 때까지 기다린 뒤 시작
)
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
$outDir = Join-Path $root "artifacts\_overnight"
New-Item -ItemType Directory -Force $outDir | Out-Null
$lock = Join-Path $outDir "running.lock"
$stopFile = Join-Path $outDir "STOP"
$status = Join-Path $outDir "status.txt"
$adb = "C:\platform-tools\adb.exe"

if (Test-Path $lock) {
    $old = Get-Content $lock -ErrorAction SilentlyContinue
    if ($old -and (Get-Process -Id ([int]$old) -ErrorAction SilentlyContinue)) { "이미 실행 중(PID $old)"; exit 0 }
}
$PID | Out-File $lock -Encoding ascii
Set-Location $root
$env:PYTHONIOENCODING = "utf-8"

try {
    if ($WaitForRun) {
        $sum = Join-Path $root "artifacts\_runs\$WaitForRun\summary_all.txt"
        "{0} 기존 실행 {1} 종료 대기" -f (Get-Date -Format "MM-dd HH:mm:ss"), $WaitForRun | Out-File $status -Append -Encoding utf8
        while (-not (Test-Path $sum) -and (Get-Date) -lt $LastStart -and -not (Test-Path $stopFile)) { Start-Sleep 30 }
        "{0} 기존 실행 종료 확인({1})" -f (Get-Date -Format "MM-dd HH:mm:ss"), (Test-Path $sum) | Out-File $status -Append -Encoding utf8
        Start-Sleep 60
    }
    $n = 0
    while ((Get-Date) -lt $LastStart -and -not (Test-Path $stopFile)) {
        $n++
        $stamp = Get-Date -Format "yyyy-MM-dd_HHmm"
        $log = Join-Path $outDir ("run_{0:D2}_{1}.txt" -f $n, $stamp)
        "{0} 회차 {1} 시작 ({2})" -f (Get-Date -Format "MM-dd HH:mm:ss"), $n, $log | Out-File $status -Append -Encoding utf8
        "[$stamp] 회차 $n 시작" | Out-File $log -Encoding utf8
        python run_all.py --yes --dut-config $DutConfig *>&1 | Out-File $log -Append -Encoding utf8
        $ec = $LASTEXITCODE
        "[$(Get-Date -Format 'yyyy-MM-dd_HHmm')] 종료 exit=$ec" | Out-File $log -Append -Encoding utf8
        "{0} 회차 {1} 종료 exit={2}" -f (Get-Date -Format "MM-dd HH:mm:ss"), $n, $ec | Out-File $status -Append -Encoding utf8
        Start-Sleep 60   # 그룹 프로세스 정리, 기기 안정화
    }
    "{0} 반복 종료 (회차 {1}, STOP={2})" -f (Get-Date -Format "MM-dd HH:mm:ss"), $n, (Test-Path $stopFile) | Out-File $status -Append -Encoding utf8

    # --- 사용자 요청: 다 돌린 뒤 GUARD_MODE_TIMEOUT 0 ---
    $cmd = @'
for f in /mnt/user0/config/setting.ini /mnt/mmc0/config/setting.ini; do [ -f $f ] || continue; cp -p $f $f.bak_gmt0_20261124 && sed -i 's/^GUARD_MODE_TIMEOUT=86400\(\r\{0,1\}\)$/GUARD_MODE_TIMEOUT=0\1/' $f; echo "$f $(diff $f.bak_gmt0_20261124 $f | grep -E '^[-+][^-+]' | tr -d '\r' | tr '\n' ' ')"; done; sync; reboot
'@
    foreach ($d in ($Devices -split ',')) { "## $d GUARD 0 적용" | Out-File $status -Append -Encoding utf8; (& $adb -s $d shell $cmd 2>&1) | Out-File $status -Append -Encoding utf8 }
    Start-Sleep 90
    $chk = @'
echo "up=$(cut -d' ' -f1 /proc/uptime) nand=$(grep '^GUARD_MODE_TIMEOUT=' /mnt/user0/config/setting.ini | tr -d '\r') sd=$(grep '^GUARD_MODE_TIMEOUT=' /mnt/mmc0/config/setting.ini 2>/dev/null | tr -d '\r') dr_app=$(pidof dr_app) $(grep -o adb_on /proc/cmdline)"
'@
    foreach ($d in ($Devices -split ',')) { "## $d after: " + ((& $adb -s $d shell $chk 2>&1) -join ' ') | Out-File $status -Append -Encoding utf8 }
    "{0} 전부 끝" -f (Get-Date -Format "MM-dd HH:mm:ss") | Out-File $status -Append -Encoding utf8
}
finally {
    Remove-Item $lock -Force -ErrorAction SilentlyContinue
}
