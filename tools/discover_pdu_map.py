"""
PDU 채널(CH1, CH2) <-> adb 시리얼 대응표 찾기.

각 채널을 짧게 껐다 켜면서 어느 기기가 반응하는지 본다.
  - Guard 모드로 가는 설정이면 adb 가 끊기지 않는다. 그래서 각 기기의 syslog 에
    '(MICOM) ACC Remove' / 'ACC Detect' 가 새로 찍혔는지로 판별한다.
  - 꺼지는 설정의 기기는 adb 가 끊기므로 차단 중 adb devices 에서 사라지는지도 본다.

건드리는 채널은 CH1, CH2 뿐이다(사용자 확인: XVD302 전용). 하네스 PduClient 의
허용 목록이 {1, 2} 라서 다른 채널은 코드 차원에서 막힌다.
전원을 내린 뒤에는 어떤 경우에도 다시 올린다(finally).

    python tools/discover_pdu_map.py              # 실행
    python tools/discover_pdu_map.py --off-s 15   # 차단 시간(초)
결과는 config/pdu_map.json 에 저장한다(duts.yaml 은 자동으로 고치지 않는다).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harness.pdu import PduClient, PduError  # noqa: E402

# ACC 채널만 끊어 본다. 2026-11-24 재배선 후 CH2/CH4 는 VCC(B+)라서 여기 넣으면 기기 전원이 통째로 끊긴다.
CHANNELS = (1, 3)
LATEST = "ls -t /mnt/user0/syslog_* 2>/dev/null | grep -v '[.][0-9]*$' | head -n 1"
EVENT_RE = re.compile(r"ACC Remove|ACC Detect|MICOM_ACC_CHANGE|Active mode -> Guard|"
                      r"Guard mode -> Active|MAIN::SHUTDOWN|\(LogWriter\) SHUTDOWN|\(LogWriter\) BOOT$")


def adb(serial: str, cmd: str, timeout: int = 30) -> str:
    r = subprocess.run(["adb", "-s", serial, "exec-out", cmd], capture_output=True, timeout=timeout)
    return (r.stdout + r.stderr).decode("utf-8", errors="replace")


def serials() -> list[str]:
    out = subprocess.run(["adb", "devices"], capture_output=True, text=True).stdout
    return [p[0] for p in (ln.split() for ln in out.splitlines()[1:]) if len(p) >= 2 and p[1] == "device"]


def baseline(serial: str) -> tuple[str, int]:
    """(최신 syslog 파일, 현재 줄 수)"""
    f = adb(serial, LATEST).strip()
    n = int(adb(serial, f"wc -l < {f}").strip() or 0) if f else 0
    return f, n


def new_events(serial: str, base: tuple[str, int]) -> list[str]:
    """기준 이후 새로 찍힌 ACC/종료/부팅 관련 줄. 파일이 바뀌었으면 새 파일 전체를 본다."""
    f0, n0 = base
    f = adb(serial, LATEST).strip()
    start = n0 + 1 if f == f0 else 1
    out = adb(serial, f"tail -n +{start} {f}", timeout=60)
    ev = []
    for ln in out.splitlines():
        s = re.sub(r"\x1b\[[0-9;]*m", "", ln)
        if EVENT_RE.search(s):
            m = re.match(r"^[A-Z][a-z]{2} +\d+ (\d\d:\d\d:\d\d) \S+ \S+ (.*)$", s)
            ev.append(f"{m.group(1)} {m.group(2)[:70]}" if m else s[:90])
    return ev


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--off-s", type=float, default=15.0, help="채널을 끊어 두는 시간(초)")
    ap.add_argument("--url", default="http://127.0.0.1:8767/mcp/PDU")
    args = ap.parse_args()

    pdu = PduClient(base_url=args.url, allowed_channels=CHANNELS)
    st = pdu.preflight()                       # 열림/연결 확인. 실패하면 여기서 멈춘다.
    chans = pdu.channels()
    print(f"PDU {st.get('port')} 연결됨")
    for ch in CHANNELS:
        info = chans.get(ch)
        print(f"  CH{ch}: {info['alias']!r}  {'ON' if info and info['on'] else 'OFF'}")
        if not info or not info["on"]:
            print(f"CH{ch} 가 이미 꺼져 있습니다. 상태를 모르는 채널은 건드리지 않습니다.")
            return 2

    devs = serials()
    print(f"adb 기기 {len(devs)}대: {devs}")
    result: dict[str, dict] = {}

    for ch in CHANNELS:
        print(f"\n=== CH{ch} 차단 {args.off_s:.0f}초 ===")
        base = {s: baseline(s) for s in devs}
        off_visible = []
        turned_off = False
        try:
            pdu.set_channel(ch, False)
            turned_off = True
            time.sleep(min(args.off_s, 8))
            off_visible = serials()            # 꺼지는 설정의 기기는 여기서 사라진다
            time.sleep(max(args.off_s - 8, 0))
        finally:
            if turned_off:
                pdu.set_channel(ch, True)      # 무슨 일이 있어도 복구
        print(f"CH{ch} 복구 완료. 기기 반응 대기...")

        # 복구 후 최대 150초: Guard 복귀(ACC Detect) 또는 재부팅 후 BOOT 까지 기다린다.
        deadline = time.monotonic() + 150
        react: dict[str, list[str]] = {}
        while time.monotonic() < deadline:
            time.sleep(5)
            now_devs = serials()
            for s in devs:
                if s not in now_devs:
                    continue
                ev = new_events(s, base[s])
                react[s] = ev
            hit = [s for s, ev in react.items() if any("ACC Remove" in e for e in ev)]
            done = [s for s in hit if any(("Guard mode -> Active" in e) or ("(LogWriter) BOOT" in e)
                                          for e in react[s])]
            if hit and len(done) == len(hit):
                break

        for s in devs:
            ev = react.get(s, [])
            hit = any("ACC Remove" in e for e in ev)
            gone = s not in off_visible
            result.setdefault(s, {})[f"CH{ch}"] = {"acc_remove": hit, "adb_dropped_while_off": gone}
            mark = "<<< 반응" if hit or gone else ""
            print(f"  {s}: ACC Remove={'O' if hit else '-'}  adb끊김={'O' if gone else '-'} {mark}")
            for e in ev[:6]:
                print(f"       {e}")

        time.sleep(10)

    mapping: dict[str, list[str]] = {f"CH{c}": [] for c in CHANNELS}
    unknown = []
    for s, r in result.items():
        hits = [c for c, v in r.items() if v["acc_remove"] or v["adb_dropped_while_off"]]
        if len(hits) == 1:
            mapping[hits[0]].append(s)
        else:
            unknown.append({"serial": s, "hits": hits})
    out = {"mapping": mapping, "unresolved": unknown, "raw": result,
           "off_s": args.off_s, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    (ROOT / "config" / "pdu_map.json").write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                                  encoding="utf-8")
    print("\n=== 대응표 ===")
    for c, ss in mapping.items():
        print(f"  {c}: {ss}")
    if unknown:
        print(f"  미확정: {unknown}")
    print(f"저장: {ROOT / 'config' / 'pdu_map.json'}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PduError as e:
        print(f"[PDU 오류] {e}")
        raise SystemExit(1)
