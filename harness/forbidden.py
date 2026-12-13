"""
금지 패턴 검사. test_spec.py(pytest)와 run_group.py 가 같이 쓴다.

known_issues 는 줄 단위가 아니라 앞뒤 문맥(CONTEXT_LINES)으로 판단한다.
스택 트레이스의 'Call trace:' 줄 자체에는 드라이버 이름이 없기 때문이다.

패턴에 skip_tags 가 있으면, 그 태그가 붙은 TC 에서는 그 패턴을 검사하지 않는다
(예: 셸 reboot 자극 TC 는 비정상 종료 기록이 자극의 성질상 나온다).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

CONTEXT_LINES = 40


def load(config_dir: Path) -> tuple[list[tuple[re.Pattern, str, frozenset]], list[re.Pattern]]:
    cfg = yaml.safe_load((config_dir / "forbidden.yaml").read_text(encoding="utf-8"))
    ki = yaml.safe_load((config_dir / "known_issues.yaml").read_text(encoding="utf-8")) or {}
    patterns = [(re.compile(f["pattern"]), f["desc"], frozenset(f.get("skip_tags") or []))
                for f in cfg["forbidden"]]
    excludes = [re.compile(k["pattern"]) for k in (ki.get("known_issues") or [])]
    return patterns, excludes


def scan(lines: list[str], patterns, excludes, tags=()) -> list[str]:
    """정규화된 줄 목록에서 금지 패턴을 찾는다. 중복 제거 전의 전체 히트를 돌려준다."""
    tags = set(tags)
    active = [(rx, desc) for rx, desc, skip in patterns if not (skip & tags)]
    hits: list[str] = []
    for i, text in enumerate(lines):
        for rx, desc in active:
            if not rx.search(text):
                continue
            ctx = "\n".join(lines[max(0, i - 5): i + CONTEXT_LINES])
            if any(x.search(ctx) for x in excludes):
                continue
            hits.append(f"[{desc}] {text[:120]}")
    return hits


def read_since(artifact: Path | None, pos: int) -> list[str]:
    """live 로그 파일(원문)을 pos 지점(약간 앞)부터 읽어 정규화된 줄로 돌려준다."""
    from .logsource import SYSLOG_RE, normalize
    if artifact is None or not Path(artifact).exists():
        return []
    with Path(artifact).open("rb") as f:
        f.seek(max(0, pos - 2000))
        data = f.read()
    out = []
    for raw in data.decode("utf-8", errors="replace").splitlines():
        m = SYSLOG_RE.match(raw)
        out.append(normalize(m.group(8) if m else raw))
    return out
