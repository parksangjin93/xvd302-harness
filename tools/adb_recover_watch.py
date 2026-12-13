"""
2026-11-24 밤 adb 자동 복구 감시 (사용자 퇴근, PC 재부팅 불가 상황).

배경: 15:22 XVD-007 재부팅 뒤 0014540 의 USB 분리 처리가 Windows 커널 드라이버에서 멈춰
     새 USB 장치가 열거되지 않음. 관리자 권한/재부팅 없이는 풀 수 없어서, 풀리는 순간을 기다린다.

하는 일 (N초마다, 최대 H시간):
  1) adb 에 잡힌 기기마다 설정 원복: /mnt/user0/config/setting.ini.harness_bak 이 있으면
     (XVD-007 이 HMW=0 으로 바꾸고 원복 못 하고 남긴 올바른 백업) NAND·SD 를 그 백업으로 되돌리고
     백업은 .harness_bak.restored_<시각> 로 이름을 바꿔 둔다(다음 하네스 실행의 오래된 백업 덮어쓰기 방지).
     재부팅은 하지 않는다(재부팅이 또 USB 를 멈출 수 있음). 값은 다음 부팅부터 적용.
  2) Qualcomm 9091 장치가 새로 열거됐는데(도착 시각이 15:22 이후) adb 에 3회 연속 안 잡히면
     (오전처럼 'cannot get serial number (31)') 그 그룹을 하네스 GroupSync.recover 로 콜드부트한다.
     그룹당 최대 2회.
  3) 모든 결과를 Desktop\\log\\xvd302_adb_recovery_20261124.txt 에 남긴다.
중단: Desktop\\log\\xvd302_adb_recovery.STOP 파일
"""
import datetime as dt
import subprocess
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harness.group import GroupSync      # noqa: E402
from harness.pdu import PduClient, PduRelay  # noqa: E402

ADB = r"C:\platform-tools\adb.exe"
LOG = Path(r"C:\Users\HW-RACK\Desktop\log\xvd302_adb_recovery_20261124.txt")
STOP = Path(r"C:\Users\HW-RACK\Desktop\log\xvd302_adb_recovery.STOP")
STUCK_SINCE = dt.datetime(2026, 11, 24, 15, 22, 0)
INTERVAL_S = 120
HOURS = 16

RESTORE_SH = r"""
ts=$(date +%Y%m%d%H%M%S)
for f in /mnt/user0/config/setting.ini /mnt/mmc0/config/setting.ini; do
  b=$f.harness_bak
  [ -f $b ] || continue
  cp -p $b $f && sync && mv $b $b.restored_$ts && echo "RESTORED $f"
done
sync
echo "NOW $(grep -hE '^(GUARD_MODE_TIMEOUT|IVADAS_HMW_EVENT_INTERVAL_VALUE|CH1_ENABLE|SPEAKER_VOLUME)=' /mnt/user0/config/setting.ini | tr -d '\r' | tr '\n' ' ')"
""".strip()


def log(msg: str) -> None:
    line = f"{dt.datetime.now():%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def run(args, timeout=30) -> str:
    try:
        r = subprocess.run(args, capture_output=True, timeout=timeout)
        return (r.stdout + r.stderr).decode("utf-8", errors="replace")
    except Exception as e:                                    # noqa: BLE001
        return f"ERR {e}"


def adb_online() -> set[str]:
    out = run([ADB, "devices"])
    return {ln.split()[0] for ln in out.splitlines()[1:] if ln.strip().endswith("device")}


def enumerated_since_stuck() -> set[str]:
    """도착 시각이 멈춘 시점 이후인 Qualcomm 9091 장치 시리얼."""
    ps = ("Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match 'VID_05C6&PID_9091\\\\[0-9]+$' } | "
          "% { $_.InstanceId.Split('\\')[-1] + ' ' + (Get-PnpDeviceProperty -InstanceId $_.InstanceId "
          "-KeyName DEVPKEY_Device_LastArrivalDate).Data.ToString('yyyy-MM-dd HH:mm:ss') }")
    out = run(["powershell", "-NoProfile", "-Command", ps], timeout=60)
    res = set()
    for ln in out.splitlines():
        p = ln.strip().split(" ", 1)
        if len(p) == 2:
            try:
                if dt.datetime.strptime(p[1], "%Y-%m-%d %H:%M:%S") > STUCK_SINCE:
                    res.add(p[0])
            except ValueError:
                pass
    return res


def main() -> None:
    raw = yaml.safe_load((ROOT / "config" / "duts.yaml").read_text(encoding="utf-8"))
    pcfg = raw["pdu"]
    groups: dict[str, dict] = {}
    for d in raw["duts"]:
        g = groups.setdefault(d["group"], {"acc": d["pdu_channel"], "vcc": d["vcc_channel"], "serials": []})
        g["serials"].append(d["serial"])
    rec = pcfg.get("recovery") or {}
    restored: set[str] = set()
    miss: dict[str, int] = {}
    cycles: dict[str, int] = {g: 0 for g in groups}
    log(f"start: interval {INTERVAL_S}s, {HOURS}h, groups={ {k: v['serials'] for k, v in groups.items()} }")
    end = time.monotonic() + HOURS * 3600
    while time.monotonic() < end and not STOP.exists():
        online = adb_online()
        fresh = enumerated_since_stuck()
        log(f"adb={sorted(online)} usb_new={sorted(fresh)}")
        for s in sorted(online - restored):
            out = run([ADB, "-s", s, "shell", RESTORE_SH], timeout=30)
            log(f"  {s} restore: {' | '.join(x.strip() for x in out.splitlines() if x.strip())}")
            if "NOW" in out:
                restored.add(s)
        for gname, g in groups.items():
            stuck = [s for s in g["serials"] if s in fresh and s not in online]
            for s in g["serials"]:
                miss[s] = miss.get(s, 0) + 1 if s in stuck else 0
            if stuck and all(miss[s] >= 3 for s in stuck) and cycles[gname] < 2:
                cycles[gname] += 1
                log(f"  {gname}: USB 열거됐는데 adb 없음 {stuck} -> 콜드부트 #{cycles[gname]}")
                try:
                    client = PduClient(base_url=pcfg["url"], allowed_channels=pcfg["allowed_channels"])
                    gs = GroupSync(PduRelay(client), g["acc"], name=gname, vcc_channel=g["vcc"])
                    log("  " + gs.recover(off_s=float(rec.get("vcc_off_s", 10)), pre_s=float(rec.get("acc_pre_s", 20))))
                    for s in stuck:
                        miss[s] = 0
                except Exception as e:                        # noqa: BLE001
                    log(f"  콜드부트 실패: {e}")
        if restored >= {s for g in groups.values() for s in g["serials"]}:
            log("6대 모두 adb 복귀 + 설정 원복 완료 -> 종료")
            return
        time.sleep(INTERVAL_S)
    log("종료 (시간 만료 또는 STOP)")


if __name__ == "__main__":
    main()
