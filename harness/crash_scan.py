"""
실행이 끝난 뒤 로그 전체에서 앱 크래시(SEGV)를 한 번 더 찾는다.

TC 의 금지 패턴 검사는 TC 본문 구간만 본다. 설정 원복 재부팅 구간이나 TC 와 TC 사이에서 난
크래시는 어느 TC 에도 안 잡힌다(2026-11-25 야간: GPS_RIL SEGV 4건이 XVD-014 의 원복 구간에서
났는데 XVD-014 는 전부 PASS 였다). 그래서 TC 판정은 건드리지 않고, 실행 요약에 따로 올린다.

spans 는 (tc_id, 시작 바이트, 끝 바이트) 목록이다. 끝은 설정 원복까지 끝난 시점이다.

2026-11-27: 앱의 시그널 핸들러는 어떤 시그널이든 'SEGV: pid is ...' 줄을 찍는다. XVD-022 는 앱 재시작을
보려고 일부러 `kill -FPE` 를 보내는데, 그 출력이 크래시 6건으로 올라왔다(새 FW 첫 실행). 그래서 SEGV 줄
바로 앞의 'sig N' 줄에서 시그널 번호를 읽고, 그 TC 가 직접 보낸 시그널이면 induced=True 로 표시해
크래시 건수와 종료 코드에서 뺀다. 시그널 번호를 못 읽었으면 실제 크래시로 본다.
"""

from __future__ import annotations

import re
from pathlib import Path

# 'dr: (GPS_RIL:1720) SEGV: pid is 1607 : name is GPS_RIL'
CRASH_RX = re.compile(rb"SEGV: pid is \d+ : name is (\S+)")
TIME_RX = re.compile(rb"^(\w{3} +\d+ \d\d:\d\d:\d\d) ")
# 'Err (dr_app:1470/MainApp.cpp:3414) sig 8'  - SEGV 줄 바로 앞에 찍힌다
SIG_RX = re.compile(rb"\([^():/]+:(\d+)/MainApp\.cpp:\d+\)\S*\s+sig (\d+)\s*$")
CRASH_TID_RX = re.compile(rb"\([^():/]+:(\d+)\) SEGV: pid is")
# sig 줄과 SEGV 줄 사이에 다른 프로세스의 로그가 끼어든다(2026-11-28 #8: adas_server 3줄이 끼어 4줄 떨어짐 →
# 3줄만 보던 때는 번호를 못 읽어 하네스가 보낸 kill -FPE 를 실제 크래시로 셌다). 그래서 줄 수가 아니라
# 같은 스레드 id(괄호 안 숫자)로 짝을 맞추고, 범위는 넉넉히 잡는다.
SIG_LOOKBACK = 60
KILL_RX = re.compile(r"\bkill\s+-(?:s\s+)?([A-Za-z]+|\d+)\b")
SIG_NAMES = {"HUP": 1, "INT": 2, "QUIT": 3, "ILL": 4, "ABRT": 6, "BUS": 7, "FPE": 8, "KILL": 9,
             "SEGV": 11, "PIPE": 13, "TERM": 15}


def sent_signals(action_values) -> set[int]:
    """TC 의 ACTION 값들에서 `kill -FPE`, `kill -11` 처럼 일부러 보내는 시그널 번호를 뽑는다."""
    out: set[int] = set()
    for v in action_values or []:
        for tok in KILL_RX.findall(str(v or "")):
            if tok.isdigit():
                out.add(int(tok))
            elif tok.upper().removeprefix("SIG") in SIG_NAMES:
                out.add(SIG_NAMES[tok.upper().removeprefix("SIG")])
    return out


def scan_file(path: str | Path | None, spans: list[tuple[str, int, int]],
              sent: dict[str, set[int]] | None = None) -> list[dict]:
    """
    크래시 목록. 각 항목: tc_id(어느 TC 구간인지, 없으면 'TC 사이'), thread, time(기기 UTC), line,
    sig(시그널 번호, 모르면 None), induced(그 TC 가 직접 보낸 시그널이면 True).
    sent 는 tc_id -> 그 TC 가 일부러 보내는 시그널 번호 집합.
    """
    if path is None or not Path(path).exists():
        return []
    sent = sent or {}
    out: list[dict] = []
    off = 0
    recent_sig: list[tuple[int, bytes, int]] = []   # (줄 번호, 스레드 id, 시그널 번호)
    with Path(path).open("rb") as f:
        for n, raw in enumerate(f):
            sm = SIG_RX.search(raw.rstrip(b"\r\n"))
            if sm:
                recent_sig.append((n, sm.group(1), int(sm.group(2))))
                recent_sig = recent_sig[-8:]
            m = CRASH_RX.search(raw)
            if m:
                tc = next((t for t, a, b in spans if a <= off < b), "TC 사이")
                tm = TIME_RX.match(raw)
                tidm = CRASH_TID_RX.search(raw)
                tid = tidm.group(1) if tidm else None
                sig = next((s for ln, t, s in reversed(recent_sig)
                            if n - ln <= SIG_LOOKBACK and t == tid), None)
                out.append({
                    "tc_id": tc,
                    "thread": m.group(1).decode("utf-8", errors="replace"),
                    "time": tm.group(1).decode() if tm else "",
                    "line": raw.decode("utf-8", errors="replace").strip()[:200],
                    "sig": sig,
                    "induced": sig is not None and sig in sent.get(tc, set()),
                })
            off += len(raw)
    return out


# ---------------------------------------------------------------------------
# 감시 항목 (2026-11-30)
# 주말 54회차에서 '통과 9,412'로 끝났는데 로그에는 6초 무영상 재시작 3건, VFE 오버플로 15건, 워치독 재시작 17건,
# 네트워크 프로세스 SEGV 1건이 있었다. 어느 TC 의 금지 패턴에도 없거나 TC 구간 밖이라 요약에 안 나왔다.
# SEGV 와 같은 방식으로 실행 뒤 로그 전체에서 찾아 요약에 올린다. TC 판정과 종료 코드는 바꾸지 않는다
# (워치독/원인 불명 재시작은 하네스의 전원 차단 때문일 수도 있어서 건수만 보여 준다).
# ---------------------------------------------------------------------------
WATCH = [
    ("무영상 재시작(exit_mode:11)", re.compile(rb"drapp exit_mode:11\b")),
    ("무영상 재시작(exit_mode:15)", re.compile(rb"drapp exit_mode:15\b")),
    # 84b136/VZ_a198de 부터는 6초 무영상이면 시스템 재부팅(exit_mode:11) 대신 앱만 재시작(exit_mode:12)하기도 한다.
    # 그 경우 위 두 줄로는 안 잡히므로 원인 줄 자체를 본다(7초, 8초 ... 로 이어 찍히는 줄은 세지 않는다).
    ("영상 6초 무수신", re.compile(rb"No video frame from SDK for 6 secs")),
    ("VFE page fault", re.compile(rb"Handle Page fault|msm_vfe_iommu_fault_handler|vfe\d fatal error")),
    ("VFE bus overflow", re.compile(rb"Bus overflow detected")),
    ("VFE reset timeout", re.compile(rb"msm_vfe\d+_reset_hardware:\d+ failed")),
    ("프로세스가 시그널로 죽음", re.compile(rb"Killed by signal \d+")),
    ("직전 종료: MICOM 워치독", re.compile(rb"PrevShutdown by MICOM WATCHDOG")),
    ("직전 종료: 원인 불명", re.compile(rb"PrevShutdown by UNKNOWN REASON")),
]


def scan_watch(path: str | Path | None, spans: list[tuple[str, int, int]]) -> list[dict]:
    """감시 항목 목록. 각 항목: kind, tc_id(없으면 'TC 사이'), time(기기 UTC), line."""
    if path is None or not Path(path).exists():
        return []
    out: list[dict] = []
    off = 0
    with Path(path).open("rb") as f:
        for raw in f:
            for kind, rx in WATCH:
                if rx.search(raw):
                    tm = TIME_RX.match(raw)
                    out.append({
                        "kind": kind,
                        "tc_id": next((t for t, a, b in spans if a <= off < b), "TC 사이"),
                        "time": tm.group(1).decode() if tm else "",
                        "line": raw.decode("utf-8", errors="replace").strip()[:200],
                    })
                    break
            off += len(raw)
    return out


def format_watch(watch_by_serial: dict[str, list[dict]]) -> list[str]:
    """요약에 넣을 줄. 종류별로 한 줄: 건수, 기기별 건수, 많이 난 TC 구간."""
    rows = [(s, w) for s, ws in watch_by_serial.items() for w in ws]
    if not rows:
        return []
    lines = [f"감시 항목 {len(rows)}건 - TC 판정과 별개로 로그 전체에서 찾은 것:"]
    for kind, _ in WATCH:
        hit = [(s, w) for s, w in rows if w["kind"] == kind]
        if not hit:
            continue
        per: dict[str, int] = {}
        tcs: dict[str, int] = {}
        for s, w in hit:
            per[s] = per.get(s, 0) + 1
            tcs[w["tc_id"]] = tcs.get(w["tc_id"], 0) + 1
        dev = ", ".join(f"{s}:{n}" for s, n in sorted(per.items()))
        top = ", ".join(f"{t}:{n}" for t, n in sorted(tcs.items(), key=lambda x: -x[1])[:4])
        lines.append(f"  {kind} {len(hit)}건  기기 [{dev}]  구간 [{top}]")
    return lines


def real_count(crashes_by_serial: dict[str, list[dict]]) -> int:
    """하네스가 보낸 시그널을 뺀 실제 크래시 건수."""
    return sum(1 for cs in crashes_by_serial.values() for c in cs if not c.get("induced"))


def format_lines(crashes_by_serial: dict[str, list[dict]]) -> list[str]:
    """요약에 넣을 줄. 크래시가 없으면 빈 목록."""
    rows = [(s, c) for s, cs in crashes_by_serial.items() for c in cs]
    real = [(s, c) for s, c in rows if not c.get("induced")]
    induced = [(s, c) for s, c in rows if c.get("induced")]
    lines: list[str] = []
    if real:
        lines.append(f"앱 크래시(SEGV) {len(real)}건 - TC 판정과 별개로 로그 전체에서 찾은 것:")
        for s, c in real:
            sig = f"sig {c['sig']}" if c.get("sig") is not None else "sig ?"
            lines.append(f"  {s}  {c['time']} UTC  스레드 {c['thread']:<12} {sig:<7} 구간 {c['tc_id']}")
    if induced:
        tcs = ", ".join(sorted({c["tc_id"] for _, c in induced}))
        lines.append(f"하네스가 보낸 시그널로 난 핸들러 출력 {len(induced)}건 ({tcs}) - 크래시로 세지 않음")
    return lines
