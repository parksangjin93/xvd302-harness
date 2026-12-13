# 2026-11-24 사용자 요청(4번): XVD302 가 재부팅 때마다 DHCP 무응답 AP(ec:1b:5f:bb:7f:01)에 붙어 IP 를 못 받는 문제 우회.
#   - 60초마다 adb 로 연결된 XVD302 를 돈다.
#   - 실행 중 wpa_supplicant 의 network 0 에 BSSID 고정이 없으면 $GoodBssid 로 고정한다 (wpa_cli set_network, 메모리에만, 파일 안 바꿈).
#   - 고정 후 IP 가 없으면 reassociate.
#   - 재부팅하면 고정이 풀리므로 다음 주기에 다시 건다.
#   - 중단: Desktop\log\wifi_pin\STOP 파일 생성
param(
    [string]$GoodBssid = "ec:1b:5f:bb:37:61",
    [string]$Serials = "0011280,0011389,0013567,0010506,0011868,0014540",
    [int]$IntervalS = 60
)
$adb = "C:\platform-tools\adb.exe"
$dir = "C:\Users\HW-RACK\Desktop\log\wifi_pin"
New-Item -ItemType Directory -Force $dir | Out-Null
$log = Join-Path $dir ("wifi_pin_{0:yyyyMMdd}.log" -f (Get-Date))
$stop = Join-Path $dir "STOP"
$lock = Join-Path $dir "running.lock"
if (Test-Path $lock) {
    $old = Get-Content $lock -ErrorAction SilentlyContinue
    if ($old -and (Get-Process -Id ([int]$old) -ErrorAction SilentlyContinue)) { "이미 실행 중(PID $old)"; exit 0 }
}
$PID | Out-File $lock -Encoding ascii
function Write-Pin([string]$m) { "{0:MM-dd HH:mm:ss} {1}" -f (Get-Date), $m | Out-File $log -Append -Encoding utf8 }
Write-Pin "start pid=$PID bssid=$GoodBssid serials=$Serials"

$probe = 'echo "B=$(wpa_cli -i wlan0 get_network 0 bssid 2>/dev/null) C=$(wpa_cli -i wlan0 status 2>/dev/null | sed -n s/^bssid=//p) S=$(wpa_cli -i wlan0 status 2>/dev/null | sed -n s/^wpa_state=//p) IP=$(ip -4 -o addr show wlan0 2>/dev/null | awk "{print \$4}")"'
$tmp = Join-Path $env:TEMP "wifi_probe.sh"
[IO.File]::WriteAllText($tmp, $probe + "`n")
$pushed = @{}
try {
    while (-not (Test-Path $stop)) {
        $online = (& $adb devices) | Select-String "`tdevice$" | ForEach-Object { ($_ -split "`t")[0] }
        foreach ($s in ($Serials -split ',')) {
            if ($online -notcontains $s) { continue }
            $up = (& $adb -s $s shell "cut -d' ' -f1 /proc/uptime" 2>$null) -join ''
            $boot = [math]::Floor([double]("0" + ($up -replace '[^\d.]', '')) )
            if (-not $pushed[$s] -or $pushed[$s] -gt $boot) {   # 재부팅되면 /tmp 가 비므로 다시 push
                & $adb -s $s push $tmp /tmp/wifi_probe.sh *> $null
            }
            $pushed[$s] = $boot
            $r = (& $adb -s $s shell sh /tmp/wifi_probe.sh 2>$null) -join ''
            if ($r -notmatch 'S=') {
                # 2026-11-26: 위의 uptime 비교는 재부팅을 놓칠 수 있다(재부팅 뒤 처음 볼 때 uptime 이 지난번보다 크면
                # 다시 안 넣는다). 그러면 /tmp 가 비어 있어서 이 기기를 로그도 없이 계속 건너뛰었다(6대 중 4대).
                # 결과가 안 나오면 스크립트가 없는 것으로 보고 다시 넣어서 한 번 더 돌린다.
                & $adb -s $s push $tmp /tmp/wifi_probe.sh *> $null
                $r = (& $adb -s $s shell sh /tmp/wifi_probe.sh 2>$null) -join ''
                if ($r -notmatch 'S=') { Write-Pin "$s probe 실패(건너뜀): $r"; continue }
                Write-Pin "$s probe 다시 넣음 (up=${boot}s)"
            }
            $pinned = $r -match ("B=" + [regex]::Escape($GoodBssid))
            $hasIp = $r -match 'IP=\d'
            if (-not $pinned) {
                & $adb -s $s shell "wpa_cli -i wlan0 set_network 0 bssid $GoodBssid >/dev/null; wpa_cli -i wlan0 roam $GoodBssid >/dev/null || wpa_cli -i wlan0 reassociate >/dev/null" 2>$null | Out-Null
                Write-Pin "$s pin (up=${boot}s) before: $r"
            } elseif (-not $hasIp -and $boot -gt 90) {
                & $adb -s $s shell "wpa_cli -i wlan0 reassociate >/dev/null" 2>$null | Out-Null
                Write-Pin "$s no IP -> reassociate: $r"
            }
        }
        Start-Sleep $IntervalS
    }
    Write-Pin "STOP file -> exit"
}
finally {
    Remove-Item $lock -Force -ErrorAction SilentlyContinue
}
