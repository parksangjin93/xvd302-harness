"""
XVD302 6대 전체 실행. 채널 그룹(ch1, ch2)을 병렬로 돌리고 결과를 한 표로 합친다.

    python run_all.py --check                 # 전원은 안 건드린다. 두 그룹 사전 점검만
    python run_all.py                         # 계획만 보여주고 멈춤 (자극 TC 가 있으면 --yes 필요)
    python run_all.py --yes                   # 6대 전체, 시트의 실행 가능한 TC 전부
    python run_all.py --yes -k XVD-003        # TC 하나만
    python run_all.py --yes --only ch1        # 한 그룹만
    python run_all.py --yes --serial          # 그룹을 한 번에 하나씩 순차로

두 그룹은 서로 다른 PDU 채널이라 독립이다. 병렬로 돌려도 한 그룹의 ACC 조작이 다른 그룹에
영향을 주지 않는다. PDU 는 COM96 한 줄을 같이 쓰지만 프로세스 간 파일 락으로 직렬화된다.
(그룹 프로세스는 DUT 별이 아니라 채널별이다. 한 채널의 3대는 한 프로세스가 조율한다.)

★ 재부팅/ACC 자극이 들어 있어서 --yes 가 필요하다. 실행 전에 확인할 것:
   - 이 PDU 채널(CH1/CH2)을 쓰는 에이징이 돌고 있지 않은지
   - 6대가 모두 같은 시간대에 재부팅/ACC 차단을 겪는다
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import yaml

from harness.console import disable_quickedit

ROOT = Path(__file__).parent


def groups_from_config(path: Path) -> list[str]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    seen: list[str] = []
    for d in raw["duts"]:
        g = d.get("group")
        if g and g not in seen:
            seen.append(g)
    return seen


def pump(proc: subprocess.Popen, tag: str, log) -> None:
    for line in proc.stdout:
        text = line.rstrip("\r\n")
        # 로그 파일에 먼저 쓴다. 콘솔이 멈춰도(창 클릭 등) 기록은 남아야 한다.
        log.write(text + "\n")
        log.flush()
        try:
            print(f"[{tag}] {text}", flush=True)
        except Exception:                                          # noqa: BLE001
            pass


def launch(group: str, extra: list[str], out_dir: Path) -> tuple[subprocess.Popen, threading.Thread, Path]:
    result = out_dir / f"{group}.json"
    cmd = [sys.executable, "-u", str(ROOT / "run_group.py"), "--group", group,
           "--result-json", str(result)] + extra
    # 자식 출력은 파이프라서 기본 인코딩(cp949)/블록 버퍼링이 된다. UTF-8 + 무버퍼로 고정한다.
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", cwd=str(ROOT), env=env)
    log = open(out_dir / f"{group}.out", "w", encoding="utf-8")
    t = threading.Thread(target=pump, args=(proc, group, log), daemon=True)
    t.start()
    return proc, t, result


def interpret(row: dict[str, str], groups: dict[str, list[str]], stimulus: list[str] | None = None) -> str:
    """TC 한 행(serial -> outcome)에서 원인 후보를 말해 준다. 단정하지 않는다."""
    bad = [s for s, o in row.items() if o in ("failed",)]
    infra = [s for s, o in row.items() if o == "infra"]
    ran = [s for s, o in row.items() if o in ("passed", "failed", "infra")]
    if not ran:
        return ""
    if infra and not bad:
        return f"장비 오류 {len(infra)}대 (FW 결함 아님: 연결/PDU/타임아웃 확인)"
    if not bad:
        return ""
    if len(bad) == len(ran) and len(ran) > 1:
        if stimulus:
            # 전 기기가 같이 실패하면 FW 결함보다 시트(순서/타임아웃 가정)나 자극이 틀렸을 가능성이 먼저다.
            return (f"전 기기 실패 → FW 결함 또는 판정식/자극 문제. 이 TC 는 {', '.join(stimulus)} 자극을 "
                    "쓰므로 실패 스텝과 로그를 열어 자극이 의도대로 걸렸는지부터 확인")
        return "전 기기 실패 → FW 결함 후보 (자극 없는 TC). 실패 스텝과 로그 확인"
    for g, ss in groups.items():
        if set(ss) <= set(bad) and len(bad) == len(ss) and len(ran) > len(ss):
            return f"{g} 그룹 3대만 실패 → 해당 채널 전원/배선 또는 그룹 공통 요인 확인"
    if len(bad) == 1:
        return f"{bad[0]} 한 대만 실패 → 개체 문제(하드웨어/SD/설정 차이) 가능"
    return f"{len(bad)}대 실패({', '.join(bad)}) → 개체/그룹 편차 확인"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dut-config", default=str(ROOT / "config" / "duts.yaml"))
    ap.add_argument("--spec", default=str(ROOT / "spec_xvd302.xlsx"))
    ap.add_argument("--only", default=None, help="실행할 그룹. 쉼표로 여러 개 (예: ch1)")
    ap.add_argument("-k", dest="filter", default=None)
    ap.add_argument("--check", action="store_true", help="사전 점검만 (전원/TC 실행 안 함)")
    ap.add_argument("--no-stimulus", action="store_true")
    ap.add_argument("--yes", action="store_true", help="재부팅/ACC 자극 TC 를 실제로 실행")
    ap.add_argument("--serial", action="store_true", help="그룹을 병렬이 아니라 순차로")
    ap.add_argument("--stagger-s", type=float, default=2.0, help="그룹 프로세스 시작 간격")
    args = ap.parse_args()
    disable_quickedit()

    cfg_path = Path(args.dut_config)
    all_groups = groups_from_config(cfg_path)
    groups = [g for g in all_groups if not args.only or g in args.only.split(",")]
    if not groups:
        raise SystemExit(f"그룹 없음. 있는 그룹: {all_groups}")

    extra = ["--dut-config", args.dut_config, "--spec", args.spec]
    if args.filter:
        extra += ["-k", args.filter]
    if args.check:
        extra += ["--check"]
    if args.no_stimulus:
        extra += ["--no-stimulus"]
    if args.yes:
        extra += ["--yes"]

    stamp = datetime.now().strftime("%Y-%m-%d-%H시%M분%S초")
    out_dir = ROOT / "artifacts" / "_runs" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"그룹 {groups} {'순차' if args.serial else '병렬'} 실행  → {out_dir}\n")

    t0 = time.monotonic()
    ends: dict[str, float] = {}               # 그룹별 프로세스 종료 시각. 콘솔 출력 지연과 무관하게 잰다

    def watch(g: str, p: subprocess.Popen) -> None:
        p.wait()
        ends[g] = time.monotonic()

    procs: list[tuple[str, subprocess.Popen, threading.Thread, Path]] = []
    if args.serial:
        for g in groups:
            p, t, r = launch(g, extra, out_dir)
            threading.Thread(target=watch, args=(g, p), daemon=True).start()
            p.wait()
            t.join()
            procs.append((g, p, t, r))
    else:
        for i, g in enumerate(groups):
            if i:
                time.sleep(args.stagger_s)
            p, t, r = launch(g, extra, out_dir)
            threading.Thread(target=watch, args=(g, p), daemon=True).start()
            procs.append((g, p, t, r))
        for _, p, t, _ in procs:
            p.wait()
            t.join()

    codes = {g: p.returncode for g, p, _, _ in procs}
    if args.check:
        return 0 if all(c == 0 for c in codes.values()) else 2
    if any(c == 3 for c in codes.values()):
        print("\n자극(재부팅/ACC)이 들어 있는 TC 가 있어 실행하지 않았습니다. 확인 후 --yes 를 붙이세요.")
        return 3

    # ---- 결과 합치기 ------------------------------------------------------------
    results = {}
    for g, _, _, r in procs:
        if r.exists():
            results[g] = json.loads(r.read_text(encoding="utf-8"))
    if not results:
        print("\n결과 파일이 없습니다 (그룹 실행이 중간에 중단된 것 같습니다).")
        return 2

    serials = [s for g in groups if g in results for s in results[g]["serials"]]
    grp_serials = {g: results[g]["serials"] for g in groups if g in results}
    tcs: list[tuple[str, str]] = []
    for g in grp_serials:
        for tc_id, v in results[g]["matrix"].items():
            if (tc_id, v["name"]) not in tcs:
                tcs.append((tc_id, v["name"]))

    short = {"passed": "PASS", "failed": "FAIL", "infra": "INFRA", "skipped": "SKIP"}
    per_group = ", ".join(f"{g} {int(ends[g] - t0)}초" for g in grp_serials if g in ends)
    lines = [f"XVD302 전체 실행 결과  {datetime.now():%Y-%m-%d %H:%M:%S}  "
             f"(그룹별 소요: {per_group}  / 전체 대기 {int(time.monotonic() - t0)}초)", ""]
    head = f"{'TC':<9}{'이름':<28}" + "".join(f"{s:<9}" for s in serials)
    lines += [head, "-" * len(head)]
    notes = []
    for tc_id, name in tcs:
        row: dict[str, str] = {}
        for g in grp_serials:
            for s, v in results[g]["matrix"].get(tc_id, {}).get("duts", {}).items():
                row[s] = v["outcome"]
        cells = "".join(f"{short.get(row.get(s, ''), '-'):<9}" for s in serials)
        lines.append(f"{tc_id:<9}{name[:26]:<28}{cells}")
        stimulus = next((results[g]["matrix"][tc_id].get("stimulus")
                         for g in grp_serials if tc_id in results[g]["matrix"]), None)
        msg = interpret(row, grp_serials, stimulus)
        if msg:
            notes.append(f"  {tc_id}: {msg}")
    lines.append("")
    tot = {"passed": 0, "failed": 0, "infra": 0, "skipped": 0}
    for g in grp_serials:
        for v in results[g]["matrix"].values():
            for d in v["duts"].values():
                tot[d["outcome"]] = tot.get(d["outcome"], 0) + 1
    lines.append(f"합계: PASS {tot['passed']} / FAIL {tot['failed']} / INFRA {tot['infra']}")
    if notes:
        lines += ["", "해석:"] + notes
    # 전원 조작 이력(그룹별)
    for g in grp_serials:
        ev = results[g].get("power_events") or []
        if ev:
            lines.append(f"\n[{g}] 전원 조작: " + " / ".join(ev))
    # 앱 크래시(SEGV): TC 판정과 별개로 로그 전체에서 찾은 것 (harness/crash_scan.py)
    from harness.crash_scan import format_lines, real_count
    crashes = {s: c for g in grp_serials for s, c in (results[g].get("crashes") or {}).items()}
    crash_lines = format_lines(crashes)
    if crash_lines:
        lines += [""] + crash_lines
    # 감시 항목(무영상 재시작, VFE 오류, 워치독 재시작 등). 판정과 종료 코드는 바꾸지 않는다.
    from harness.crash_scan import format_watch
    watch = {s: w for g in grp_serials for s, w in (results[g].get("watch") or {}).items()}
    watch_lines = format_watch(watch)
    if watch_lines:
        lines += [""] + watch_lines
    text = "\n".join(lines)
    (out_dir / "summary_all.txt").write_text(text, encoding="utf-8")
    print("\n" + "=" * 60 + "\n" + text + "\n" + "=" * 60)
    print(f"저장: {out_dir / 'summary_all.txt'}")
    return 0 if tot["failed"] == 0 and tot["infra"] == 0 and not real_count(crashes) else 1


if __name__ == "__main__":
    sys.exit(main())
