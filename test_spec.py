"""
시트 기반 테스트.

테스트 함수는 하나뿐이다. 케이스는 시트에서 온다.
금지 패턴 검사는 모든 TC 에 자동 적용된다(autouse).
"""

from __future__ import annotations

import pytest

from harness import forbidden as fb
from harness.dut import DutTimeout, InfraError
from harness.verdict import run_tc


def test_case(request, dut, case, dut_config, forbidden, record_property, ev):
    if case.blocked_by:
        # --run-blocked 는 오프라인에서만 먹는다. live 에서 막힌 TC 를 돌리면 안 된다.
        offline = request.config.getoption("--mode") == "offline"
        if not (offline and request.config.getoption("--run-blocked")):
            pytest.skip(f"blocked: {case.blocked_by}")
    # SHELL_CHECK 는 기기에 직접 명령을 보내므로 오프라인 재생에서는 실행할 수 없다.
    if any(s.type == "SHELL_CHECK" for s in case.steps) and not hasattr(dut, "shell"):
        pytest.skip("live 전용 (SHELL_CHECK)")

    record_property("tc_id", case.tc_id)
    record_property("tags", ",".join(case.tags))
    ev.emit("tc_start", tc_id=case.tc_id, name=case.name,
            steps=len(case.checks), tags=case.tags)

    try:
        result = run_tc(dut, case, default_timeout=dut_config.default_timeout_s, ev=ev)
    except InfraError:
        raise
    except DutTimeout as e:
        pytest.fail(f"{case.tc_id} 자극 실패: {e}", pytrace=False)

    if result.results and result.results[0].at is not None:
        record_property("first_hit_s", round(result.results[0].at, 3))

    # 통과/실패와 무관하게 스텝별 근거(어떤 줄을 언제 잡았는지)를 남긴다.
    ev.emit("tc_steps", tc_id=case.tc_id,
            steps=[{
                "no": r.step.no, "type": r.step.type, "method": r.step.method,
                "match": r.step.match, "value": r.step.value,
                "passed": r.passed, "at": r.at, "line": r.line, "reason": r.reason,
            } for r in result.results],
            absent_hits=list(result.absent_hits))

    if not result.passed:
        pytest.fail(result.report(), pytrace=False)


@pytest.fixture(autouse=True)
def check_forbidden(request, dut, forbidden, setting_guard):
    """모든 테스트에 자동 적용. 테스트가 통과해도 금지 패턴이 나오면 실패시킨다."""
    mark = _mark(dut)
    yield
    patterns, excludes = forbidden
    case = request.node.callspec.params.get("case") if hasattr(request.node, "callspec") else None
    tags = getattr(case, "tags", [])           # skip_tags 가 걸린 패턴은 이 TC 에서 제외된다
    hits = fb.scan(_collect_since(dut, mark), patterns, excludes, tags)
    if hits:
        uniq = list(dict.fromkeys(hits))[:15]
        pytest.fail(f"금지 패턴 {len(hits)}건 검출 (중복 제거 {len(uniq)}종):\n"
                    + "\n".join(uniq), pytrace=False)


def _mark(dut):
    """현재 위치. offline 은 재생 인덱스, live 는 로그 파일의 바이트 오프셋."""
    src = dut.source
    if hasattr(src, "_lines"):
        return ("idx", getattr(src, "_i", 0))
    art = getattr(src, "artifact", None)
    try:
        return ("pos", str(art), art.stat().st_size if art else 0)
    except OSError:
        return ("pos", str(art), 0)


def _collect_since(dut, mark) -> list[str]:
    src = dut.source
    if mark[0] == "idx":
        lines = [ln.text for ln in getattr(src, "_lines", [])]
        # 오프라인은 TC 가 끝난 지점(_i)까지만 본다. 뒤쪽은 이 TC 의 구간이 아니다.
        end = getattr(src, "_i", len(lines))
        return lines[max(0, mark[1] - 5): end]

    _, path, pos = mark
    art = getattr(src, "artifact", None)
    cur = str(art) if art else path
    if cur != path:
        pos = 0
    from pathlib import Path as _Path
    p = _Path(cur)
    if not p.exists():
        return []
    with p.open("rb") as f:
        f.seek(max(0, pos - 2000))
        data = f.read()
    # 파일에는 원문이 들어 있으므로 시트/금지 패턴과 같은 형태로 정규화해서 본다.
    from harness.logsource import SYSLOG_RE, normalize
    out = []
    for raw in data.decode("utf-8", errors="replace").splitlines():
        m = SYSLOG_RE.match(raw)
        out.append(normalize(m.group(8) if m else raw))
    return out
