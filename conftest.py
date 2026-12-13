"""
pytest 공통 설정 (XVD302 / adb).

두 가지 모드로 같은 테스트를 돌린다.
  --mode offline  기기에서 받은 syslog 재생 (판정식 검증용)
  --mode live     실제 DUT (adb)

먼저 offline 으로 판정식을 잡고 나서 live 로 넘어간다.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from harness import spec
from harness.dut import AdbDut, DutConfig, InfraError, OfflineDut
from harness.events import EventWriter, read_events
from harness.logsource import AdbLogSource, SyslogFileSource
from harness.setting_guard import setting_guard  # noqa: F401  (fixture, check_forbidden 이 요청)
from harness.store import Store

ROOT = Path(__file__).parent
ARTIFACTS = ROOT / "artifacts"


def pytest_addoption(parser):
    parser.addoption("--mode", default="offline", choices=["live", "offline"])
    parser.addoption("--spec", default=str(ROOT / "spec_xvd302.xlsx"))
    parser.addoption("--dut", default=None, help="config/duts.yaml 의 DUT 이름")
    parser.addoption("--no-stimulus", action="store_true",
                     help="자극을 주지 않고 흐르는 로그만 판정")
    parser.addoption("--dut-config", default=str(ROOT / "config" / "duts.yaml"))
    parser.addoption("--replay", default=None,
                     help="offline 모드에서 재생할 syslog 파일/폴더 (여러 개는 ; 로 구분)")
    parser.addoption("--product", default=None, help="시트의 PRODUCT 필터 (기본: DUT 값)")
    parser.addoption("--run-blocked", action="store_true",
                     help="offline 전용: BLOCKED_BY 가 있는 TC 도 재생해서 판정식을 검증한다 "
                          "(자극 수단이 없어 live 에서 못 돌리는 TC 의 VALUE 확인용)")


def pytest_configure(config):
    config.addinivalue_line("markers", "infra: 장비 문제로 실패 (FW 결함 아님)")
    config.addinivalue_line("markers", "blocked: 자극 수단 미비로 실행 불가")
    art = _artifact_dir(config)
    art.mkdir(parents=True, exist_ok=True)
    config._art = art                                       # noqa: SLF001
    config._ev = EventWriter(art / "events.jsonl")          # noqa: SLF001
    raw = _dut_raw(config)
    print(f"[{raw.get('name')}] 산출물 -> {art}")
    config._ev.emit("run_start",                            # noqa: SLF001
                    mode=config.getoption("--mode"),
                    product=config.getoption("--product") or raw.get("product", "XVD"),
                    dut=raw.get("name", "dut"),
                    spec=Path(config.getoption("--spec")).name,
                    replay=config.getoption("--replay") or None)


def pytest_unconfigure(config):
    ev = getattr(config, "_ev", None)
    if ev is None:
        return
    ev.emit("run_end")
    ev.close()
    art = getattr(config, "_art", ARTIFACTS)                 # noqa: SLF001
    raw = _dut_raw(config)
    try:
        events, _ = read_events(art / "events.jsonl")
        Store(ARTIFACTS / "runs.db").ingest(events)
    except Exception as e:                                   # noqa: BLE001
        print(f"[warn] 결과 적재 실패: {e}")
    try:
        from harness.report import write_summary
        p = write_summary(art, raw.get("name", "dut"), raw.get("product", "?"))
        print(f"\n요약: {p}")
        print(p.read_text(encoding="utf-8"))
    except Exception as e:                                   # noqa: BLE001
        print(f"[warn] 요약 생성 실패: {e}")


@pytest.fixture(scope="session")
def ev(request):
    return request.config._ev                                # noqa: SLF001


# --------------------------------------------------------------------------
# 설정
# --------------------------------------------------------------------------

def _dut_raw(config) -> dict:
    raw = yaml.safe_load(Path(config.getoption("--dut-config")).read_text(encoding="utf-8"))
    entries = raw["duts"]
    want = config.getoption("--dut")
    if want:
        hit = [d for d in entries if d.get("name") == want]
        if not hit:
            raise SystemExit(f"--dut {want!r} 없음. 있는 DUT: {[d.get('name') for d in entries]}")
        entry = hit[0]
    else:
        entry = entries[0]
    return {**(raw.get("defaults") or {}), **entry}


def _artifact_dir(config) -> Path:
    raw = _dut_raw(config)
    base = Path(raw["log_dir"]) if raw.get("log_dir") else ARTIFACTS / raw.get("name", "dut")
    return base / datetime.now().strftime("%Y-%m-%d-%H시%M분%S초")


@pytest.fixture(scope="session")
def dut_config(request) -> DutConfig:
    raw = _dut_raw(request.config)
    known = {f.name for f in DutConfig.__dataclass_fields__.values()}
    return DutConfig(**{k: v for k, v in raw.items() if k in known})


@pytest.fixture(scope="session")
def product(request, dut_config) -> str:
    return request.config.getoption("--product") or dut_config.product


@pytest.fixture(scope="session")
def forbidden():
    """(패턴 목록, known_issues 제외 목록). harness/forbidden.py 가 해석한다."""
    from harness import forbidden as fb
    return fb.load(ROOT / "config")


# --------------------------------------------------------------------------
# 시트 -> 테스트 파라미터화
# --------------------------------------------------------------------------

def pytest_generate_tests(metafunc):
    if "case" not in metafunc.fixturenames:
        return
    cases = spec.load(metafunc.config.getoption("--spec"))
    prod = metafunc.config.getoption("--product") or _dut_raw(metafunc.config).get("product", "XVD")
    selected, ids = [], []
    for tc in cases:
        if not tc.applies_to(prod) or not tc.checks:
            continue
        selected.append(tc)
        ids.append(f"{tc.tc_id}-{tc.name[:28]}")
    metafunc.parametrize("case", selected, ids=ids)


def pytest_collection_modifyitems(items):
    """회귀 감시용(regression_watch) TC 는 xfail(strict) 로 표시한다 (CRX 하네스와 같은 규칙)."""
    for item in items:
        case = item.callspec.params.get("case") if hasattr(item, "callspec") else None
        if case is not None and "regression_watch" in getattr(case, "tags", []):
            item.add_marker(pytest.mark.xfail(
                reason=f"{case.tc_id}: 회귀 감시 중 - FW 수정 전까지 실패가 정상 상태",
                strict=True))


# --------------------------------------------------------------------------
# DUT
# --------------------------------------------------------------------------

@pytest.fixture(scope="session")
def dut(request, dut_config):
    mode = request.config.getoption("--mode")
    art = getattr(request.config, "_art", ARTIFACTS)         # noqa: SLF001

    if mode == "offline":
        log = request.config.getoption("--replay")
        if not log:
            pytest.fail("offline 모드에는 --replay 가 필요합니다", pytrace=False)
        src = SyslogFileSource([p for p in log.split(";") if p])
        src.start()
        yield OfflineDut(dut_config, src)
        src.stop()
        return

    if not dut_config.serial:
        pytest.fail(f"{dut_config.name}: serial 이 비어 있습니다", pytrace=False)
    src = AdbLogSource(dut_config.serial, run_dir=art)
    src.start()
    if not src.wait_connected(30):
        src.stop()
        pytest.fail(f"adb 로 {dut_config.serial} 에 연결되지 않습니다 (adb devices 확인)",
                    pytrace=False)

    # 전원 컨트롤러는 시리얼-채널 대응표가 확정되기 전에는 붙이지 않는다.
    # (한 채널에 3대가 묶여 있어 잘못 건드리면 같은 채널의 다른 시험을 죽인다.)
    d = AdbDut(dut_config, src, relay=None)
    d.no_stimulus = request.config.getoption("--no-stimulus")
    if d.no_stimulus:
        print("[관찰 모드] 자극을 주지 않습니다.")
    try:
        yield d
    finally:
        src.stop()


@pytest.fixture(autouse=True)
def _fail_fast_on_infra(request, dut):
    """장비가 안 붙으면 남은 TC 를 빨리 접는다."""
    if getattr(request.session, "_infra_streak", 0) >= 2:
        pytest.skip("장비 오류가 연속 발생해 이후 TC 를 건너뜁니다 (첫 실패 사유를 확인하세요)")
    yield


@pytest.fixture(autouse=True)
def _offline_rewind(request, dut):
    """offline 모드는 TC 마다 로그 처음부터 다시 훑는다."""
    if request.config.getoption("--mode") == "offline":
        dut.source.seek_start()
    yield


# --------------------------------------------------------------------------
# 리포트: InfraError 를 FW 결함과 분리한다
# --------------------------------------------------------------------------

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    is_infra = bool(call.excinfo and isinstance(call.excinfo.value, InfraError))
    if is_infra:
        rep.sections.append(("장비 오류", str(call.excinfo.value)))
        item.add_marker(pytest.mark.infra)
        item.session._infra_streak = getattr(item.session, "_infra_streak", 0) + 1
    elif rep.when == "call" and rep.passed:
        item.session._infra_streak = 0

    # 결과는 teardown 까지 끝난 뒤 한 번만 낸다. 금지 패턴 검사(autouse fixture)는
    # teardown 에서 실패하므로, call 단계에서 바로 내면 '통과'로 집계되어 실패가 가려진다.
    if rep.when == "call":
        item._call_info = (rep, is_infra)                    # noqa: SLF001
        return
    if rep.when != "teardown":
        return
    info = getattr(item, "_call_info", None)
    ev_ = getattr(item.config, "_ev", None)                  # noqa: SLF001
    if info is None or ev_ is None:
        return
    crep, call_infra = info
    td_failed = rep.failed
    case = item.callspec.params.get("case") if hasattr(item, "callspec") else None
    if call_infra:
        outcome = "infra"
    elif crep.failed or td_failed:
        outcome = "failed"
    elif crep.skipped:
        outcome = "skipped"
    else:
        outcome = "passed"
    reason = ""
    if outcome != "passed" and outcome != "skipped":
        parts = []
        if not crep.passed:
            parts.append(str(crep.longrepr))
        if td_failed:
            parts.append(str(rep.longrepr))
        reason = "\n".join(parts)[-2500:]
    ev_.emit("tc_done",
             tc_id=getattr(case, "tc_id", item.name),
             name=getattr(case, "name", ""),
             tags=list(getattr(case, "tags", [])),
             outcome=outcome,
             duration_s=round(crep.duration + rep.duration, 2),
             reason=reason)


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    cases = spec.load(config.getoption("--spec"))
    raw = _dut_raw(config)
    prod = config.getoption("--product") or raw.get("product", "XVD")
    s = spec.summarize(cases, prod)
    tr = terminalreporter
    tr.write_sep("=", f"자동화 커버리지 [{raw.get('name', 'dut')} / {prod}]")
    tr.write_line(f"  시트 전체 TC     : {s['total']}")
    tr.write_line(f"  {prod} 대상 TC     : {s['product']}")
    tr.write_line(f"  실행 가능        : {s['runnable']}")
    tr.write_line(f"  blocked          : {s['blocked']}")
    for reason, n in s["blocked_reasons"].items():
        tr.write_line(f"      - {reason}: {n}")
