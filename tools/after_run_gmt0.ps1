# 2026-11-23 사용자 요청: 다음 전체 실행(run_all, XVD-017 포함)이 끝나면 5대 GUARD_MODE_TIMEOUT 86400 -> 0 으로 되돌린다.
# NAND·SD 둘 다 한 줄만 바꾸고, 각 파일 옆에 .bak_gmt0_20261123 백업을 남긴다. 결과는 artifacts\_runs\gmt0_apply_*.txt.
param([int]$DeadlineHours = 6, [string]$Devices = "0011280,0011389,0010506,0011868,0014540")
$root = Split-Path $PSScriptRoot -Parent
$runs = Join-Path $root "artifacts\_runs"
$adb = "C:\platform-tools\adb.exe"
$devs = $Devices -split ','
$since = Get-Date
$deadline = $since.AddHours($DeadlineHours)
$out = Join-Path $runs ("gmt0_apply_{0:yyyyMMdd-HHmmss}.txt" -f $since)
"watch start $since (deadline $deadline)" | Out-File $out -Encoding utf8

$done = $null
while ((Get-Date) -lt $deadline -and -not $done) {
    Start-Sleep 30
    $done = Get-ChildItem $runs -Recurse -Filter summary_all.txt -EA SilentlyContinue |
        Where-Object { $_.LastWriteTime -gt $since -and (Select-String -Path $_.FullName -Pattern 'XVD-017' -Quiet) } |
        Select-Object -First 1
}
if (-not $done) { "TIMEOUT: 전체 실행 결과가 없어 적용하지 않음" | Out-File $out -Append -Encoding utf8; exit 2 }
"run finished: $($done.FullName) $($done.LastWriteTime)" | Out-File $out -Append -Encoding utf8
Start-Sleep 30   # 그룹 프로세스 정리 대기

$cmd = @'
for f in /mnt/user0/config/setting.ini /mnt/mmc0/config/setting.ini; do [ -f $f ] || continue; cp -p $f $f.bak_gmt0_20261123 && sed -i 's/^GUARD_MODE_TIMEOUT=86400\(\r\{0,1\}\)$/GUARD_MODE_TIMEOUT=0\1/' $f; echo "$f $(diff $f.bak_gmt0_20261123 $f | grep -E '^[-+][^-+]' | tr -d '\r' | tr '\n' ' ')"; done; sync; reboot
'@
foreach ($d in $devs) { "## $d apply" | Out-File $out -Append -Encoding utf8; (& $adb -s $d shell $cmd 2>&1) | Out-File $out -Append -Encoding utf8 }
Start-Sleep 90
$chk = @'
echo "up=$(cut -d' ' -f1 /proc/uptime) nand=$(grep '^GUARD_MODE_TIMEOUT=' /mnt/user0/config/setting.ini | tr -d '\r') sd=$(grep '^GUARD_MODE_TIMEOUT=' /mnt/mmc0/config/setting.ini 2>/dev/null | tr -d '\r') dgm=$(grep '^DELAYED_GUARD_MODE=' /mnt/user0/config/setting.ini | tr -d '\r') vol=$(grep '^SPEAKER_VOLUME=' /mnt/user0/config/setting.ini | tr -d '\r') dr_app=$(pidof dr_app)"
'@
foreach ($d in $devs) { "## $d after: " + ((& $adb -s $d shell $chk 2>&1) -join ' ') | Out-File $out -Append -Encoding utf8 }
"done $(Get-Date)" | Out-File $out -Append -Encoding utf8
Get-Content $out -Encoding utf8
