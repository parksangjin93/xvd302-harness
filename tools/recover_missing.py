"""
회차 사이 adb 복구 (2026-12-07). run_overnight.ps1 이 회차 전에 기기가 모자라면 부른다.

  python tools\\recover_missing.py            # adb 에 없는 기기가 있는 그룹만 콜드부트
  python tools\\recover_missing.py --dry-run  # 무엇을 할지만 출력 (전원 조작 없음)

배경: 12/04~12/07 반복에서 기기 커널의 `UsbFfs-worker: page allocation failure` 로 adb 가 죽으면
전원을 껐다 켜기 전에는 돌아오지 않았다. 실행 중에는 run_group 이 그룹당 3회까지 콜드부트로 살리지만,
그 횟수를 다 쓰고 끝난 뒤에는 살릴 주체가 없어서 run_overnight 가 "adb 5/6 대" 로 멈췄다(12/05 03:51).

하는 일:
  - duts.yaml 의 그룹별로 adb 에 없는 시리얼을 찾는다.
  - 빠진 기기가 있는 그룹만 run_group 의 복구와 같은 순서로 콜드부트한다
    (ACC OFF -> acc_pre_s -> VCC OFF vcc_off_s -> ACC ON -> VCC ON). 같은 그룹의 정상 기기도 같이 꺼진다.
  - boot_wait_s 동안 adb 복귀를 기다린다.
  - 채널은 duts.yaml 의 allowed_channels 안에서만 쓴다. ACC/VCC 채널이 꺼져 있으면(누가 일부러 꺼 둔 것일 수
    있다) 그 그룹은 건드리지 않는다.

종료 코드: 0 = 전부 adb 에 있음(복구 포함), 1 = 아직 빠진 기기 있음, 2 = PDU/설정 문제로 시도 못 함
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harness.group import GroupSync                  # noqa: E402
from harness.pdu import PduClient, PduRelay          # noqa: E402


def adb_serials() -> set[str]:
    try:
        r = subprocess.run(["adb", "devices"], capture_output=True, timeout=20)
    except Exception:                                 # noqa: BLE001
        return set()
    out = r.stdout.decode("utf-8", errors="replace")
    return {ln.split()[0] for ln in out.splitlines()[1:] if ln.strip().endswith("\tdevice")}


def load_groups(raw: dict) -> dict[str, dict]:
    """{그룹: {"acc": ch, "vcc": ch, "serials": [...]}}. 채널이 그룹 안에서 하나로 안 정해지면 ValueError."""
    defaults = raw.get("defaults") or {}
    groups: dict[str, dict] = {}
    for d in raw["duts"]:
        d = {**defaults, **d}
        g = d.get("group")
        if not g:
            continue
        acc, vcc = d.get("pdu_channel"), d.get("vcc_channel")
        cur = groups.setdefault(g, {"acc": acc, "vcc": vcc, "serials": []})
        if acc is None or vcc is None or acc == vcc or (cur["acc"], cur["vcc"]) != (acc, vcc):
            raise ValueError(f"그룹 {g} 의 ACC/VCC 채널이 하나로 정해지지 않았습니다 ({d.get('name')})")
        cur["serials"].append(str(d["serial"]))
    return groups


def missing_by_group(groups: dict[str, dict], online: set[str]) -> dict[str, list[str]]:
    return {g: lost for g, v in groups.items() if (lost := [s for s in v["serials"] if s not in online])}


def wait_back(serials: list[str], timeout_s: float, poll_s: float = 10.0, online_fn=adb_serials,
              sleep=time.sleep, clock=time.monotonic) -> list[str]:
    """timeout_s 뒤에도 adb 에 없는 시리얼."""
    deadline = clock() + timeout_s
    lost = [s for s in serials if s not in online_fn()]
    while lost and clock() < deadline:
        sleep(poll_s)
        on = online_fn()
        lost = [s for s in lost if s not in on]
    return lost


def recover(groups: dict[str, dict], pcfg: dict, online_fn=adb_serials, make_group=None, channels_fn=None,
            dry_run: bool = False, log=print, wait_fn=wait_back) -> int:
    lost = missing_by_group(groups, online_fn())
    if not lost:
        log("adb: 전부 연결됨. 할 일 없음")
        return 0
    allowed = [int(c) for c in (pcfg.get("allowed_channels") or [])]
    rec = pcfg.get("recovery") or {}
    off_s, pre_s = float(rec.get("vcc_off_s", 10)), float(rec.get("acc_pre_s", 20))
    boot_wait = float(rec.get("boot_wait_s", 300))
    rc = 0
    for g, serials in lost.items():
        acc, vcc = int(groups[g]["acc"]), int(groups[g]["vcc"])
        log(f"{g}: adb 없음 {serials} -> 콜드부트 (ACC CH{acc} / VCC CH{vcc})")
        if acc not in allowed or vcc not in allowed:
            log(f"{g}: CH{acc}/CH{vcc} 가 allowed_channels {allowed} 밖이라 건드리지 않음")
            rc = max(rc, 2)
            continue
        if dry_run:
            log(f"{g}: --dry-run 이라 전원은 조작하지 않음")
            rc = max(rc, 1)
            continue
        try:
            chans = channels_fn()
            off = [c for c in (acc, vcc) if not chans[c]["on"]]
            if off:
                log(f"{g}: CH{off} 가 꺼져 있음. 상태를 모르는 채널은 켜지 않음")
                rc = max(rc, 2)
                continue
            log("  " + make_group(g, acc, vcc).recover(off_s=off_s, pre_s=pre_s))
        except Exception as e:                        # noqa: BLE001
            log(f"{g}: 콜드부트 실패: {e}")
            rc = max(rc, 2)
            continue
        still = wait_fn(serials, boot_wait)
        log(f"{g}: 복구 결과 " + ", ".join(f"{s} {'실패' if s in still else 'OK'}" for s in serials))
        if still:
            rc = max(rc, 1)
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dut-config", default=str(ROOT / "config" / "duts.yaml"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    # 인코딩은 바꾸지 않는다. run_overnight.ps1 이 출력을 콘솔 코드페이지(cp949)로 읽어서,
    # utf-8 로 내보내면 overnight.log 에 한글이 깨져 찍혔다(2026-12-08 22:28). run_all.py 도 기본값을 쓴다.
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace", line_buffering=True)
        except Exception:                             # noqa: BLE001
            pass
    raw = yaml.safe_load(Path(args.dut_config).read_text(encoding="utf-8"))
    pcfg = raw.get("pdu") or {}
    try:
        groups = load_groups(raw)
    except ValueError as e:
        print(e)
        return 2
    allowed = [int(c) for c in (pcfg.get("allowed_channels") or [])]
    client = PduClient(base_url=pcfg.get("url", "http://127.0.0.1:8767/mcp/PDU"),
                       timeout_s=float(pcfg.get("timeout_s", 5.0)),
                       min_gap_s=float(pcfg.get("min_gap_s", 0.15)),
                       allowed_channels=allowed)
    relay = PduRelay(client)
    return recover(groups, pcfg,
                   make_group=lambda g, acc, vcc: GroupSync(relay, acc, name=g, vcc_channel=vcc),
                   channels_fn=client.channels, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
