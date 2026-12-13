# 주말 무인 반복 실행용 래퍼. 작업 스케줄러가 3시간마다 부른다.
#   - 이전 실행이 아직 돌고 있으면 이번 회차는 건너뛴다(겹치면 PDU 채널을 두 프로세스가 같이 만진다).
#   - 결과는 run_all.py 가 artifacts\_runs\<시각>\ 에 남기고, 콘솔 출력은 artifacts\_weekend\ 에 남긴다.
#   - 하네스/시트/기기 설정은 건드리지 않는다. 실행만 한다.
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
$outDir = Join-Path $root "artifacts\_weekend"
New-Item -ItemType Directory -Force $outDir | Out-Null
$lock = Join-Path $outDir "running.lock"
$stamp = Get-Date -Format "yyyy-MM-dd_HHmm"
$log = Join-Path $outDir "run_$stamp.txt"

if (Test-Path $lock) {
    $old = Get-Content $lock -ErrorAction SilentlyContinue
    if ($old -and (Get-Process -Id ([int]$old) -ErrorAction SilentlyContinue)) {
        "[$stamp] 이전 실행(PID $old)이 아직 돌고 있어 이번 회차는 건너뜀" | Out-File (Join-Path $outDir "skipped.txt") -Append -Encoding utf8
        exit 0
    }
}
$PID | Out-File $lock -Encoding ascii

try {
    Set-Location $root
    $env:PYTHONIOENCODING = "utf-8"
    "[$stamp] 시작" | Out-File $log -Encoding utf8
    python run_all.py --yes *>&1 | Out-File $log -Append -Encoding utf8
    "[$(Get-Date -Format 'yyyy-MM-dd_HHmm')] 종료 exit=$LASTEXITCODE" | Out-File $log -Append -Encoding utf8
}
finally {
    Remove-Item $lock -Force -ErrorAction SilentlyContinue
}
