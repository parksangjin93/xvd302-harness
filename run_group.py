"""
PDU 채널 그룹 단위 실행기 (live).

한 PDU 채널에 DUT 3대가 묶여 있어서 ACC 자극은 3대에 동시에 걸린다. 이 실행기는 같은
채널의 DUT 들을 한 프로세스에서 스레드로 함께 돌린다. 같은 TC 를 같은 순서로 진행하고,
ACC 자극 스텝에서는 GroupSync 가 전원을 그룹당 한 번만 조작한다.
CH1 그룹과 CH2 그룹은 서로 독립이라 프로세스를 따로 띄워 병렬로 돌려도 된다.

    python run_group.py --group ch1 --check       # 전원은 안 건드린다. 사전 점검만
    python run_group.py --group ch1               # 시트의 실행 가능한 TC 전부
    python run_group.py --group ch2 -k XVD-001    # TC 하나만
    python run_group.py --group ch1 --no-stimulus # 자극 없이 흐르는 로그만 판정

결과 해석 (같은 TC 를 3대가 돌리므로 판별력이 생긴다)
    3대 모두 실패   확실한 FW 결함 후보
    1대만 실패      그 개체 문제 (하드웨어 편차, SD 카드, 설정 차이)
    매번 다른 대가 실패   테스트가 불안정한 것

★ ACC 자극 TC 는 설정이 Guard 로 가는 값일 때만 의미가 있다(XVD-005 가 전제를 확인한다).
★ 이 PDU 채널은 에이징도 쓴다. 에이징이 돌고 있는 시간대에는 실행하지 말 것.
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import yaml

from harness import crash_scan
from harness import forbidden as fb
from harness import spec
from harness.console import disable_quickedit
from harness.dut import AdbDut, DutConfig, DutTimeout, InfraError
from harness.events import EventWriter, read_events
from harness.group import GroupSync
from harness.logsource import AdbLogSource
from harness.pdu import PduClient, PduError, PduRelay
from harness.setting_guard import TAG as SETTING_TAG, SettingGuard
from harness.store import Store
from harness.verdict import run_tc

ROOT = Path(__file__).parent
ARTIFACTS = ROOT / "artifacts"


def load_cfg(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def pick_members(raw: dict, group: str) -> list[dict]:
    defaults = raw.get("defaults") or {}
    mem = [{**defaults, **d} for d in raw["duts"] if d.get("group") == group]
    if not mem:
        names = sorted({d.get("group") for d in raw["duts"] if d.get("group")})
        raise SystemExit(f"그룹 {group!r} 없음. 있는 그룹: {names}")
    chans = {m.get("pdu_channel") for m in mem}
    if len(chans) != 1 or None in chans:
        raise SystemExit(f"그룹 {group} 의 pdu_channel 이 하나로 정해지지 않았습니다: {chans}")
    # 2026-11-24 재배선(CH1 ACC/CH2 VCC, CH3 ACC/CH4 VCC) 이후 vcc_channel 은 필수.
    # 없으면 옛 배선(CH2 = ch2 그룹 ACC) 기준 설정일 수 있다. 그 설정으로 ACC 를 끊으면
    # 실제로는 ch1 그룹의 B+ 가 끊기므로 실행하지 않는다.
    vccs = {m.get("vcc_channel") for m in mem}
    if len(vccs) != 1 or None in vccs:
        raise SystemExit(f"그룹 {group} 의 vcc_channel 이 하나로 정해지지 않았습니다: {vccs}. "
                         "2026-11-24 이전 배선 기준 설정 파일일 수 있습니다(config/duts.yaml 참고).")
    if vccs == chans:
        raise SystemExit(f"그룹 {group}: ACC 채널과 VCC 채널이 같습니다 (CH{next(iter(chans))})")
    return mem


class Member:
    """그룹의 DUT 한 대와 그 실행 산출물."""

    def __init__(self, entry: dict, art_root: Path):
        known = {f.name for f in DutConfig.__dataclass_fields__.values()}
        self.cfg = DutConfig(**{k: v for k, v in entry.items() if k in known})
        self.art = art_root / self.cfg.name / datetime.now().strftime("%Y-%m-%d-%H시%M분%S초")
        self.art.mkdir(parents=True, exist_ok=True)
        self.ev = EventWriter(self.art / "events.jsonl")
        self.src: AdbLogSource | None = None
        self.dut: AdbDut | None = None
        self.alive = True
        self.infra_streak = 0
        self.counts = {"passed": 0, "failed": 0, "skipped": 0, "infra": 0}
        self.tc_spans: list[tuple[str, int, int]] = []     # (tc_id, 로그 시작 바이트, 끝 바이트)


class _SkipRun(Exception):
    """스냅샷 실패로 TC 본문을 건너뛴다(내부용)."""


def run_member_tc(m: Member, case, default_timeout: float) -> dict:
    """한 DUT 가 TC 하나를 돌린다(스레드에서 호출). 예외는 결과로 바꿔서 돌려준다."""
    d = m.dut
    art = m.src.artifact
    try:
        pos = art.stat().st_size
    except OSError:
        pos = 0
    m.ev.emit("tc_start", tc_id=case.tc_id, name=case.name, steps=len(case.checks), tags=case.tags)
    t0 = time.monotonic()
    out = {"name": m.cfg.name, "outcome": "passed", "reason": ""}

    # setting_change TC 는 setting.ini 를 바꾼다. pytest 경로(test_spec.py)는 setting_guard fixture 가
    # 원복하지만 이 경로는 pytest 를 거치지 않으므로 여기서 같은 가드를 건다.
    # 스냅샷이 실패하면 TC 를 돌리지 않는다(바꾼 뒤 되돌릴 수단이 없다).
    guard = None
    if SETTING_TAG in case.tags and hasattr(d, "shell"):
        guard = SettingGuard(d, emit=lambda name, **kw: m.ev.emit(name, tc_id=case.tc_id, **kw))
        try:
            guard.snapshot()
        except InfraError as e:
            out.update(outcome="infra", reason=f"setting.ini 스냅샷 실패 - TC 를 실행하지 않았다: {e}")
            guard = None
            skip_run = True
        else:
            skip_run = False
    else:
        skip_run = False

    try:
        if skip_run:
            raise _SkipRun()
        res = run_tc(d, case, default_timeout=default_timeout, ev=m.ev)
        m.ev.emit("tc_steps", tc_id=case.tc_id, steps=[{
            "no": r.step.no, "type": r.step.type, "method": r.step.method,
            "match": r.step.match, "value": r.step.value, "passed": r.passed,
            "at": r.at, "line": r.line, "reason": r.reason} for r in res.results],
            absent_hits=list(res.absent_hits))
        if not res.passed:
            out.update(outcome="failed", reason=res.report())
    except _SkipRun:
        pass
    except InfraError as e:
        out.update(outcome="infra", reason=str(e))
    except DutTimeout as e:
        out.update(outcome="failed", reason=f"{case.tc_id} 자극 실패: {e}")
    except Exception as e:                                         # noqa: BLE001
        out.update(outcome="infra", reason=f"예상치 못한 오류: {type(e).__name__}: {e}")

    # 금지 패턴 검사 (pytest 의 autouse fixture 와 같은 규칙)
    if out["outcome"] in ("passed", "failed"):
        hits = fb.scan(fb.read_since(art, pos), *m_forbidden, tags=case.tags)
        if hits:
            uniq = list(dict.fromkeys(hits))[:15]
            msg = f"금지 패턴 {len(hits)}건 검출 (중복 제거 {len(uniq)}종):\n" + "\n".join(uniq)
            out["reason"] = (out["reason"] + "\n" + msg).strip()
            out["outcome"] = "failed"

    # 설정 원복. 금지 패턴 검사가 끝난 뒤에 한다: 복원 재부팅이 남기는 SW FAULT 줄이 이 TC 의 실패로
    # 잡히지 않게. 복원이 확인되지 않으면 이 DUT 는 바뀐 설정으로 남아 있을 수 있으니 이후 TC 에서 뺀다.
    if guard is not None:
        try:
            guard.restore()
        except InfraError as e:
            out["outcome"] = "infra"
            out["reason"] = (out["reason"] + "\n" + f"설정 원복 실패: {e}").strip()
            m.alive = False

    # 실행이 끝난 뒤 크래시를 어느 TC 구간에서 났는지 가리려고 로그 파일 위치를 남긴다(원복 구간 포함)
    try:
        m.tc_spans.append((case.tc_id, pos, art.stat().st_size))
        # 이 TC 가 일부러 보내는 시그널(XVD-022 의 kill -FPE 등). 그 핸들러 출력은 크래시로 세지 않는다.
        sent = crash_scan.sent_signals([getattr(a, "value", "") for a in getattr(case, "actions", [])])
        if sent:
            m.tc_sent = {**getattr(m, "tc_sent", {}), case.tc_id: sent}
    except (OSError, AttributeError):          # 로그 파일이 없거나(단위 시험의 가짜 멤버) 못 읽으면 건너뛴다
        pass

    out["duration_s"] = round(time.monotonic() - t0, 2)
    m.ev.emit("tc_done", tc_id=case.tc_id, name=case.name, tags=list(case.tags),
              outcome=out["outcome"], duration_s=out["duration_s"],
              reason="" if out["outcome"] == "passed" else out["reason"][-2500:])
    return out


m_forbidden: tuple = ([], [])

# 기기를 재부팅하거나 ACC 를 끊는 자극. 이런 TC 는 --yes 가 있어야 실행한다.
STIMULUS = {"REBOOT", "HARD_REBOOT", "ACC_BLINK", "ACC_CYCLE", "POWER_CYCLE", "VCC_BLINK", "ACC_SHUTDOWN"}


def is_stimulus(action_value: str) -> bool:
    return action_value.split(":")[0].strip().upper() in STIMULUS


# ---- adb 자동 복구 (2026-11-24 3단계) ----------------------------------------------
# 2026-11-23 밤샘에서 XVD-010/011 재부팅 뒤 4대 adb 가 안 돌아와 12시간 동안 시험이 0회였다.
# 전원을 손으로 뽑았다 꽂아야 살아났다. VCC 채널이 생겼으므로 TC 가 끝날 때 adb 가 없는 기기가
# 있으면 일정 시간 기다렸다가 그 그룹을 콜드부트해서 살린다. 같은 그룹의 정상 기기도 함께 꺼진다.
def adb_online(serial: str, timeout: float = 8.0) -> bool:
    import subprocess
    try:
        r = subprocess.run(["adb", "-s", serial, "get-state"], capture_output=True, timeout=timeout)
    except Exception:                                              # noqa: BLE001
        return False
    return r.stdout.decode("utf-8", errors="replace").strip() == "device"


def wait_online(members: list, timeout_s: float, poll_s: float = 10.0) -> list:
    """timeout_s 동안 기다린 뒤에도 adb 가 없는 멤버 목록."""
    deadline = time.monotonic() + timeout_s
    missing = [m for m in members if not adb_online(m.cfg.serial)]
    while missing and time.monotonic() < deadline:
        time.sleep(poll_s)
        missing = [m for m in missing if not adb_online(m.cfg.serial)]
    return missing


def adb_uptime(serial: str, timeout: float = 8.0) -> float | None:
    """기기 uptime(초). 못 읽으면 None."""
    import subprocess
    try:
        r = subprocess.run(["adb", "-s", serial, "shell", "cut -d. -f1 /proc/uptime"],
                           capture_output=True, timeout=timeout)
        return float(r.stdout.decode("utf-8", errors="replace").strip())
    except Exception:                                              # noqa: BLE001
        return None


def wait_settled(members: list, min_uptime_s: float, timeout_s: float, poll_s: float = 5.0) -> list:
    """모든 멤버의 uptime 이 min_uptime_s 를 넘을 때까지 기다린다. timeout_s 뒤에도 못 넘긴 멤버 목록.

    2026-12-08: 콜드부트 복구 뒤 adb 만 붙으면 바로 다음 TC 로 넘어가서, 앱이 아직 올라오는 중인
    기기에서 TC 가 돌았다(12/07 회차 4: XVD-020 복구 직후 XVD-022 가 #2 는 BOOT 1초 뒤, #4 는 BOOT
    9초 전에 시작해 둘 다 실패). 재부팅 자극으로 시작하지 않는 TC 는 이걸 못 견딘다."""
    if min_uptime_s <= 0:
        return []
    deadline = time.monotonic() + timeout_s
    pending = list(members)
    while True:
        pending = [m for m in pending if (adb_uptime(m.cfg.serial) or 0) < min_uptime_s]
        if not pending or time.monotonic() >= deadline:
            return pending
        time.sleep(poll_s)


def recover_group(group, members: list, active: list, results: dict, tc_id: str, rec: dict,
                  state: dict) -> None:
    """TC 직후 adb 가 없는 기기가 있으면 기다렸다가 콜드부트로 살린다. results 에 사유를 덧붙인다."""
    if not rec.get("enabled", True) or group.vcc_channel is None:
        return
    lost = wait_online(active, float(rec.get("adb_wait_s", 180)))
    if not lost:
        return
    names = ", ".join(m.cfg.serial for m in lost)
    if state["count"] >= int(rec.get("max_per_run", 3)):
        print(f"           ! adb 미복귀({names}) - 이번 실행의 자동 복구 횟수({state['count']})를 다 써서 복구하지 않음")
        for m in lost:
            m.alive = False
        return
    state["count"] += 1
    off_s, pre_s = float(rec.get("vcc_off_s", 10)), float(rec.get("acc_pre_s", 20))
    print(f"           ! adb 미복귀({names}) {rec.get('adb_wait_s', 180)}s - 그룹 {group.name} 콜드부트 복구 "
          f"#{state['count']} (ACC CH{group.channel} OFF -> {pre_s:.0f}s -> VCC CH{group.vcc_channel} OFF "
          f"{off_s:.0f}s -> ACC ON -> VCC ON)")
    for m in members:
        m.ev.emit("power_recovery", tc_id=tc_id, lost=[x.cfg.serial for x in lost],
                  acc_channel=group.channel, vcc_channel=group.vcc_channel, n=state["count"])
    ok = False
    try:
        state["events"].append(group.recover(off_s=off_s, pre_s=pre_s))
        ok = True
    except Exception as e:                                         # noqa: BLE001
        print(f"           ! 콜드부트 실패: {e}")
    still = wait_online(lost, float(rec.get("boot_wait_s", 300))) if ok else lost
    if ok:
        # 콜드부트는 그룹 전체가 겪는다. 안 빠졌던 기기도 adb 가 다시 붙고 앱이 올라올 때까지 기다린다.
        others = [m for m in active if m not in lost]
        late = wait_online(others, float(rec.get("boot_wait_s", 300)))
        if late:
            print("           ! 콜드부트 뒤 adb 미복귀(원래 붙어 있던 기기): "
                  + ", ".join(m.cfg.serial for m in late))
        back_all = [m for m in active if m not in still and m not in late]
        settle = float(rec.get("settle_uptime_s", 90))
        slow = wait_settled(back_all, settle, settle + 60)
        if slow:
            print(f"           ! 부팅 안정 대기({settle:.0f}s) 시간 초과: "
                  + ", ".join(m.cfg.serial for m in slow))
    for m in members:
        m.ev.emit("power_recovery_done", tc_id=tc_id, ok=ok and not still,
                  still_lost=[x.cfg.serial for x in still])
    for m in lost:
        back = m not in still
        note = (f"[장비] TC 뒤 adb 가 {rec.get('adb_wait_s', 180)}s 안에 안 돌아와 그룹 콜드부트로 "
                + ("복구함" if back else "복구 시도했으나 실패"))
        r = results.get(m.cfg.name)
        if r is not None:
            r["reason"] = (r.get("reason", "") + "\n" + note).strip()
            r["recovered"] = back
        if back:
            m.alive = True
            m.infra_streak = 0
        else:
            m.alive = False
    print("           ! 복구 결과: " + ", ".join(
        f"{m.cfg.serial} {'OK' if m not in still else '실패'}" for m in lost))


def first_failure(reason: str) -> str:
    """실패 사유에서 '처음 깨진 지점'을 한 줄로 뽑는다. 끝부분이 아니라 앞부분이 원인이다
    (뒤 스텝은 '앞 스텝 실패로 미실행'이라 정보가 없다)."""
    lines = [ln.strip() for ln in reason.splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if ln.startswith("[FAIL]") or ln.startswith("[금지") or "금지 패턴" in ln or ln.startswith("[장비"):
            if "금지 패턴" in ln:                         # 헤더 다음 줄이 실제로 걸린 로그
                tail = lines[i + 1: i + 2]
            else:
                tail = [x for x in lines[i + 1: i + 3] if x.startswith(("기대", "사유"))]
            return " / ".join([ln] + tail)[:260]
    return " / ".join(lines[:2])[:220] if lines else "(사유 없음)"


def main() -> int:
    global m_forbidden
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--group", required=True, help="duts.yaml 의 group (예: ch1)")
    ap.add_argument("--spec", default=str(ROOT / "spec_xvd302.xlsx"))
    ap.add_argument("--dut-config", default=str(ROOT / "config" / "duts.yaml"))
    ap.add_argument("-k", dest="filter", default=None, help="TC_ID/이름에 포함된 문자열")
    ap.add_argument("--check", action="store_true", help="사전 점검만 (전원/TC 실행 안 함)")
    ap.add_argument("--no-stimulus", action="store_true", help="자극 없이 흐르는 로그만 판정")
    ap.add_argument("--yes", action="store_true",
                    help="재부팅/ACC 자극이 들어 있는 TC 를 실제로 실행한다 (없으면 계획만 보여주고 멈춤)")
    ap.add_argument("--result-json", default=None, help="TC x DUT 결과를 JSON 으로 저장 (run_all 이 사용)")
    args = ap.parse_args()
    disable_quickedit()
    for s in (sys.stdout, sys.stderr):                 # 파이프로 받는 쪽(run_all)이 항상 UTF-8 로 읽는다
        try:
            s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:                              # noqa: BLE001
            pass

    raw = load_cfg(Path(args.dut_config))
    members_cfg = pick_members(raw, args.group)
    ch = int(members_cfg[0]["pdu_channel"])            # ACC 채널 (자극은 이 채널만 끊는다)
    vcc_ch = int(members_cfg[0]["vcc_channel"])        # VCC 채널 (1단계: 켜져 있는지만 확인)
    pcfg = raw.get("pdu") or {}
    allowed = [int(c) for c in (pcfg.get("allowed_channels") or [])]
    for c in (ch, vcc_ch):
        if c not in allowed:
            raise SystemExit(f"CH{c} 는 allowed_channels {allowed} 밖입니다. 중단합니다.")
    m_forbidden = fb.load(ROOT / "config")

    # ---- PDU 사전 점검 ---------------------------------------------------------
    client = PduClient(base_url=pcfg.get("url", "http://127.0.0.1:8767/mcp/PDU"),
                       timeout_s=float(pcfg.get("timeout_s", 5.0)),
                       min_gap_s=float(pcfg.get("min_gap_s", 0.15)),
                       allowed_channels=allowed)
    relay = PduRelay(client)
    alias = members_cfg[0].get("pdu_alias") or None
    vcc_alias = members_cfg[0].get("vcc_alias") or None
    acc_key, vcc_key = f"{args.group}(ACC)", f"{args.group}(VCC)"
    try:
        # 그룹 전체가 한 채널이므로 매핑은 그룹 이름 하나로 넘긴다(DUT 별로 넘기면 채널 중복 오류).
        aliases = {k: v for k, v in ((acc_key, alias), (vcc_key, vcc_alias)) if v}
        relay.preflight({acc_key: ch, vcc_key: vcc_ch}, aliases or None)
        chans = client.channels()
        # 별칭에 VCC 가 들어 있는 채널을 ACC 자극용으로 쓰지 않는다(배선/설정 어긋남 방지).
        if "vcc" in str(chans[ch].get("alias", "")).lower():
            raise PduError(f"ACC 로 설정된 CH{ch} 의 별칭이 '{chans[ch].get('alias')}' 입니다. "
                           "VCC 채널을 ACC 자극에 쓰지 않습니다. 배선/설정을 확인하세요.")
        if not chans[vcc_ch]["on"]:
            raise PduError(f"VCC CH{vcc_ch} 가 꺼져 있습니다. 상태를 모르는 채널은 켜지 않습니다.")
        if not chans[ch]["on"]:
            raise PduError(f"ACC CH{ch} 가 꺼져 있습니다. 상태를 모르는 채널은 켜지 않습니다.")
    except PduError as e:
        print(f"[PDU 점검 실패] {e}")
        return 2
    print(f"PDU ACC CH{ch} / VCC CH{vcc_ch} 확인 (그룹 {args.group}, {len(members_cfg)}대)")

    # ---- DUT 연결 ---------------------------------------------------------------
    art_root = ARTIFACTS
    members = [Member(e, art_root) for e in members_cfg]
    rec = pcfg.get("recovery") or {}
    group = GroupSync(relay, ch, name=args.group, vcc_channel=vcc_ch,
                      pc_pre_s=float(rec.get("power_cycle_pre_s", 30)))
    rec_state = {"count": 0, "events": []}
    for m in members:
        m.src = AdbLogSource(m.cfg.serial, run_dir=m.art)
        m.src.start()
    for m in members:
        if not m.src.wait_connected(30):
            m.alive = False
            print(f"[{m.cfg.name}] adb 연결 안 됨 - 이 그룹 실행에서 제외")
        m.dut = AdbDut(m.cfg, m.src, relay=relay, group=group)
        m.dut.no_stimulus = args.no_stimulus
        m.ev.emit("run_start", mode="live", product="XVD", dut=m.cfg.name,
                  spec=Path(args.spec).name, replay=None, group=args.group)
    alive = [m for m in members if m.alive]
    if len(alive) < len(members):
        print(f"주의: 같은 채널의 {len(members) - len(alive)}대는 연결이 안 되지만 ACC 자극에는 함께 "
              "영향을 받습니다.")
    if not alive:
        print("연결된 기기가 없습니다.")
        return 2

    if args.check:
        print("\n사전 점검 완료 (전원/TC 는 실행하지 않음):")
        for m in members:
            print(f"  {m.cfg.name} ({m.cfg.serial}): {'연결됨' if m.alive else '연결 안 됨'}")
        for m in members:
            m.src.stop()
            m.ev.close()
        return 0

    # ---- TC 실행 ----------------------------------------------------------------
    cases = [c for c in spec.load(args.spec) if c.applies_to("XVD") and c.checks]
    if args.filter:
        cases = [c for c in cases if args.filter in c.tc_id or args.filter in c.name]
    default_timeout = alive[0].cfg.default_timeout_s

    # 재부팅/ACC 자극이 들어 있는 TC 는 --yes 없이는 실행하지 않는다. 그룹의 3대가 같이 재부팅/
    # ACC 차단을 겪고, 같은 PDU 채널을 쓰는 다른 시험(에이징 등)도 영향을 받는다.
    runnable = [c for c in cases if not c.blocked_by]
    stim = {c.tc_id: [a.value for a in c.actions if is_stimulus(a.value)] for c in runnable}
    stim = {k: v for k, v in stim.items() if v}
    if stim and not args.yes and not args.no_stimulus:
        print("\n이 실행에는 기기를 재부팅하거나 ACC 를 끊는 TC 가 들어 있습니다:")
        for tc_id, acts in stim.items():
            print(f"  {tc_id}: {', '.join(acts)}")
        print(f"그룹 {args.group}({len(members)}대, CH{ch})가 함께 영향을 받습니다. "
              "에이징 등 같은 채널의 다른 시험이 없는지 확인한 뒤 --yes 를 붙여 다시 실행하세요.")
        for m in members:
            m.src.stop()
            m.ev.close()
        return 3
    print(f"\nTC {len(cases)}개를 {len(alive)}대가 동시에 실행합니다.\n")
    matrix: dict[str, dict[str, dict]] = {}

    rc = 0
    try:
        for case in cases:
            if case.blocked_by:
                print(f"{case.tc_id} SKIP  blocked: {case.blocked_by}")
                for m in members:                 # 모니터/집계에 스킵이 보이게 이벤트를 남긴다
                    m.ev.emit("tc_done", tc_id=case.tc_id, name=case.name, tags=list(case.tags),
                              outcome="skipped", duration_s=0, reason=f"BLOCKED: {case.blocked_by}")
                    m.counts["skipped"] += 1
                continue
            active = [m for m in members if m.alive]
            if not active:
                print("남은 기기가 없어 중단합니다.")
                break
            group.begin_tc([m.cfg.name for m in active])
            results: dict[str, dict] = {}

            def work(mm: Member, cc=case):
                try:
                    results[mm.cfg.name] = run_member_tc(mm, cc, default_timeout)
                finally:
                    # 이 기기는 이번 TC 를 끝냈다. 같은 그룹의 나머지가 이 기기를 기다리지 않게 한다(R1).
                    group.leave(mm.cfg.name)

            ths = [threading.Thread(target=work, args=(m,), daemon=True) for m in active]
            for t in ths:
                t.start()
            for t in ths:
                t.join()
            group.ensure_on()                 # 어떤 경우에도 전원이 꺼진 채 남지 않게
            # adb 가 안 돌아온 기기가 있으면 기다렸다가 그룹 콜드부트로 살린다(3단계)
            recover_group(group, members, active, results, case.tc_id, rec, rec_state)

            cells = []
            matrix[case.tc_id] = {"name": case.name, "stimulus": stim.get(case.tc_id, []), "duts": {
                m.cfg.serial: {k: v for k, v in results.get(
                    m.cfg.name, {"outcome": "infra", "reason": "결과 없음"}).items() if k != "name"}
                for m in active}}
            for m in active:
                r = results.get(m.cfg.name, {"outcome": "infra", "reason": "결과 없음"})
                m.counts[r["outcome"]] = m.counts.get(r["outcome"], 0) + 1
                if r.get("recovered"):
                    m.infra_streak = 0        # 콜드부트로 살렸으면 연속 장비 오류를 새로 센다
                else:
                    m.infra_streak = m.infra_streak + 1 if r["outcome"] == "infra" else 0
                if m.infra_streak >= 2:
                    m.alive = False           # 장비 오류가 연속되면 이후 TC 에서 뺀다
                cells.append(f"{m.cfg.serial} {r['outcome'].upper():<6}")
                if r["outcome"] in ("failed", "infra"):
                    rc = 1
            print(f"{case.tc_id:<8} {case.name[:26]:<26} " + " | ".join(cells))
            for m in active:
                r = results.get(m.cfg.name)
                if r and r["outcome"] in ("failed", "infra"):
                    print(f"           └ {m.cfg.serial}: {first_failure(r['reason'])}")
    finally:
        try:
            group.ensure_on()
        finally:
            for m in members:
                m.src.stop()
                m.ev.emit("run_end")
                m.ev.close()

    # ---- 요약 -------------------------------------------------------------------
    from harness.report import write_summary
    print("\n=== 그룹 요약 ===")
    for m in members:
        try:
            events, _ = read_events(m.art / "events.jsonl")
            Store(ARTIFACTS / "runs.db").ingest(events)
            p = write_summary(m.art, m.cfg.name, "XVD")
            print(f"  {m.cfg.serial}: {m.counts}   {p}")
        except Exception as e:                                     # noqa: BLE001
            print(f"  {m.cfg.serial}: {m.counts}   (요약 생성 실패: {e})")
    if group.events:
        print("전원 조작 이력:", " / ".join(group.events))
    if rec_state["count"]:
        print(f"adb 자동 복구(콜드부트) {rec_state['count']}회: " + " / ".join(rec_state["events"]))
    # 로그 전체에서 앱 크래시를 한 번 더 찾는다. TC 판정은 그대로 두고 요약에만 올린다.
    crashes: dict[str, list[dict]] = {}
    for m in members:
        try:
            found = crash_scan.scan_file(m.src.artifact if m.src else None, m.tc_spans,
                                         getattr(m, "tc_sent", {}))
        except Exception as e:                                     # noqa: BLE001
            print(f"  {m.cfg.serial}: 크래시 검색 실패: {e}")
            continue
        if found:
            crashes[m.cfg.serial] = found
    for ln in crash_scan.format_lines(crashes):
        print(ln)
    # 감시 항목(무영상 재시작, VFE 오류, 워치독 재시작 등)도 같은 방식으로 찾는다. 판정과 종료 코드는 그대로.
    watch: dict[str, list[dict]] = {}
    for m in members:
        try:
            found = crash_scan.scan_watch(m.src.artifact if m.src else None, m.tc_spans)
        except Exception as e:                                     # noqa: BLE001
            print(f"  {m.cfg.serial}: 감시 항목 검색 실패: {e}")
            continue
        if found:
            watch[m.cfg.serial] = found
    for ln in crash_scan.format_watch(watch):
        print(ln)
    if crash_scan.real_count(crashes):
        rc = 1
    if args.result_json:
        import json
        Path(args.result_json).write_text(json.dumps(
            {"group": args.group, "channel": ch, "vcc_channel": vcc_ch, "serials": [m.cfg.serial for m in members],
             "matrix": matrix, "power_events": group.events, "recoveries": rec_state["count"],
             "crashes": crashes, "watch": watch},
            ensure_ascii=False, indent=2), encoding="utf-8")
    return rc


if __name__ == "__main__":
    sys.exit(main())
