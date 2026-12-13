"""
하네스 밖에서 받은 로그(ON/OFF 에이징, 하이로딩, adb 상시 로그)를 금지 패턴으로 훑는다.

하네스는 ON/OFF 에이징을 직접 돌리지 않는다. 그래서 '재현이 어려웠다'로 분류된
크래시(XVD302-365, 408, 477, 558 등)는 에이징 로그를 이 스크립트로 훑어야 잡힌다.
패턴은 config/forbidden.yaml 을, 제외 규칙은 config/known_issues.yaml 을 그대로 쓴다.
하네스 TC 와 같은 기준이라 패턴을 한 곳에서만 관리하면 된다.

    python tools/scan_crash_logs.py <파일|폴더|glob> [...]
    python tools/scan_crash_logs.py D:\\aging\\20261118 --out report.md
    python tools/scan_crash_logs.py log.txt --skip-tag reboot_stimulus   # 셸 reboot 로 만든 로그

폴더를 주면 그 아래 *.log, *.txt 를 모두 읽는다.
줄 형식은 syslog(하네스·adb 상시 로그)와 시리얼 캡처('[hh:mm:ss.mmm] ...') 둘 다 받는다.
패턴이 줄 일부만 보므로 형식이 달라도 검출은 된다.
"""

from __future__ import annotations

import argparse
import collections
import glob
import io
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from harness import forbidden as fb                    # noqa: E402
from harness.logsource import SYSLOG_RE, normalize     # noqa: E402

BOOT_RX = re.compile(r"\(LogWriter\) BOOT\b")
GUARD_RX = re.compile(r"Active mode -> Guard mode")
MAX_SHOW = 20                                          # 패턴별로 보여줄 히트 줄 수


def collect(args: list[str]) -> list[Path]:
    files: list[Path] = []
    for a in args:
        p = Path(a)
        if p.is_dir():
            files += sorted(x for x in p.rglob("*") if x.suffix.lower() in (".log", ".txt"))
        elif p.is_file():
            files.append(p)
        else:
            files += sorted(Path(x) for x in glob.glob(a, recursive=True))
    return files


def scan_file(path: Path, patterns, excludes, skip: set[str]) -> dict:
    active = [(rx, desc) for rx, desc, tags in patterns if not (tags & skip)]
    lines = []
    with path.open(encoding="utf-8", errors="replace") as f:
        for raw in f:
            raw = raw.rstrip("\r\n")
            m = SYSLOG_RE.match(raw)
            lines.append(normalize(m.group(8) if m else raw))
    hits: list[tuple[str, int, str]] = []
    for i, text in enumerate(lines):
        for rx, desc in active:
            if not rx.search(text):
                continue
            ctx = "\n".join(lines[max(0, i - 5): i + fb.CONTEXT_LINES])
            if any(x.search(ctx) for x in excludes):       # known_issues 에 걸리면 제외
                continue
            hits.append((desc, i + 1, text[:200]))
    return {
        "lines": len(lines),
        "boots": sum(1 for t in lines if BOOT_RX.search(t)),
        "guards": sum(1 for t in lines if GUARD_RX.search(t)),
        "hits": hits,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--skip-tag", action="append", default=[],
                    help="forbidden.yaml 의 skip_tags 와 같은 뜻. 예: reboot_stimulus")
    ap.add_argument("--out", help="결과를 이 파일(markdown)에도 저장")
    a = ap.parse_args()

    patterns, excludes = fb.load(ROOT / "config")
    files = collect(a.paths)
    if not files:
        print("읽을 파일이 없다:", a.paths)
        return 2

    buf = io.StringIO()
    total = collections.Counter()
    shown = collections.Counter()
    print(f"# 크래시 서명 스캔\n\n- 패턴 {len(patterns)}종 (config/forbidden.yaml), 파일 {len(files)}개"
          f"{', skip_tags=' + ','.join(a.skip_tag) if a.skip_tag else ''}\n", file=buf)
    print("| 파일 | 줄 | BOOT | Active→Guard | 히트 |\n|---|---|---|---|---|", file=buf)
    details = []
    for p in files:
        r = scan_file(p, patterns, excludes, set(a.skip_tag))
        print(f"| {p} | {r['lines']} | {r['boots']} | {r['guards']} | {len(r['hits'])} |", file=buf)
        for desc, ln, text in r["hits"]:
            total[desc] += 1
            if shown[desc] < MAX_SHOW:
                shown[desc] += 1
                details.append((desc, f"{p}:{ln}", text))

    print("\n## 패턴별 합계\n", file=buf)
    if not total:
        print("히트 없음.", file=buf)
    for desc, n in total.most_common():
        print(f"- {desc}: {n}", file=buf)
    if details:
        print(f"\n## 히트 줄 (패턴별 최대 {MAX_SHOW}개)\n", file=buf)
        for desc, where, text in sorted(details):
            print(f"- [{desc}] `{where}`\n  `{text}`", file=buf)

    out = buf.getvalue()
    sys.stdout.reconfigure(encoding="utf-8")
    print(out)
    if a.out:
        Path(a.out).write_text(out, encoding="utf-8")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
