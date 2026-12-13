"""
GroupSync 단위 시험. 실기기/PDU 없이 가짜 기기와 가짜 릴레이로 조율 로직과 실패 경로를 본다.

  python -m pytest tests/test_group.py --noconftest -v

루트 conftest.py 는 DUT/로그 fixture 를 요구하므로 단위 시험에는 --noconftest 가 필요하다.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from harness.dut import AdbDut, DutConfig, DutTimeout, InfraError  # noqa: E402
from harness.group import GroupSync  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore")


class FakeRelay:
    def __init__(self, fail_off: bool = False):
        self.calls: list[tuple[bool, float]] = []
        self.is_on = True
        self.fail_off = fail_off

    def set(self, ch: int, on: bool) -> None:
        if not on and self.fail_off:
            raise RuntimeError("PDU 응답 없음")
        self.calls.append((on, time.monotonic()))
        self.is_on = on


class FakeDut:
    """ACC Remove 는 릴레이가 꺼진 동안, ACC Detect 는 꺼졌다 켜진 뒤에 보인다."""

    def __init__(self, name: str, relay: FakeRelay, blind: bool = False):
        self.cfg = DutConfig(name=name, acc_timeout_s=1.5)
        self.relay = relay
        self.blind = blind
        self.was_off = False

    def wait_log(self, pattern: str, timeout: float) -> float:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.relay.is_on:
                self.was_off = True
            if "Remove" in pattern and self.was_off and not self.blind:
                return 0.0
            if "Detect" in pattern and self.was_off and self.relay.is_on:
                return 0.0
            time.sleep(0.02)
        raise DutTimeout(f"{self.cfg.name}: {pattern} 미검출")


def run_group(group: GroupSync, duts: list, off_s: float, start_delays=None):
    """각 DUT 를 스레드로 돌려 {name: None|예외} 를 돌려준다."""
    out: dict[str, BaseException | None] = {}
    start_delays = start_delays or {}

    def work(d):
        time.sleep(start_delays.get(d.cfg.name, 0))
        try:
            group.acc_blink(d, off_s)
            out[d.cfg.name] = None
        except BaseException as e:                                  # noqa: BLE001
            out[d.cfg.name] = e

    ths = [threading.Thread(target=work, args=(d,), daemon=True) for d in duts]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=20)
        assert not t.is_alive(), "스레드가 끝나지 않았다 (데드락)"
    return out


def test_normal_cycle_touches_power_once():
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=5)
    duts = [FakeDut(f"d{i}", relay) for i in range(3)]
    g.begin_tc(3)
    res = run_group(g, duts, off_s=0.4, start_delays={"d1": 0.1, "d2": 0.25})   # 도착 시각이 달라도
    assert all(v is None for v in res.values()), res
    assert [on for on, _ in relay.calls] == [False, True]          # 전원은 한 번 끄고 한 번 켠다
    assert relay.calls[1][1] - relay.calls[0][1] >= 0.4            # 차단 시간 유지
    assert relay.is_on and not g.is_off


def test_one_dut_misses_acc_remove_power_still_restored():
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=5)
    duts = [FakeDut("a", relay), FakeDut("b", relay, blind=True), FakeDut("c", relay)]
    g.begin_tc(3)
    res = run_group(g, duts, off_s=0.3)
    assert isinstance(res["b"], InfraError)                         # 못 본 기기는 장비 오류
    assert res["a"] is None and res["c"] is None                    # 나머지는 정상
    assert relay.is_on                                              # 전원은 복구
    assert [on for on, _ in relay.calls] == [False, True]


def test_pdu_off_failure_breaks_cleanly():
    relay = FakeRelay(fail_off=True)
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=5)
    duts = [FakeDut(f"d{i}", relay) for i in range(3)]
    g.begin_tc(3)
    res = run_group(g, duts, off_s=0.3)
    assert all(v is not None for v in res.values())                 # 전원 실패 처리
    assert any(isinstance(v, InfraError) for v in res.values())
    assert relay.is_on                                              # 끊지 못했으니 켜진 채
    assert not g.is_off
    # 차단 명령이 나간 뒤 확인에서 실패했을 수도 있으므로 '복구 시도'가 반드시 있어야 한다.
    assert relay.calls and relay.calls[-1][0] is True


def test_member_never_arrives_others_proceed_after_timeout():
    # 2026-11-30 R2: 한 대가 끝내 안 오면 시간 초과 뒤 온 기기끼리 진행한다(전에는 둘 다 InfraError 였다).
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=1.0)
    duts = [FakeDut("a", relay), FakeDut("b", relay)]               # 3 이라고 해 놓고 2대만 도착
    g.begin_tc(3)
    t0 = time.monotonic()
    res = run_group(g, duts, off_s=0.2)
    assert all(v is None for v in res.values()), res
    assert 1.0 <= time.monotonic() - t0 < 10                        # 1초는 기다렸다
    assert [on for on, _ in relay.calls] == [False, True]
    assert relay.is_on and not g.is_off
    assert any(e.startswith("DROP") for e in g.events)              # 빠진 기기가 있었다는 기록


# ---- 2026-11-30: 한 대가 빠져도 나머지는 계속한다 (설계안_그룹_이탈_처리_20261130.md) ----

def spawn(fn, *args):
    out = {}

    def run():
        try:
            out["v"] = fn(*args)
        except BaseException as e:                                  # noqa: BLE001
            out["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, out


def test_R1_끝난_기기를_빼면_나머지_둘이_바로_진행한다():
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=30)            # 시간 초과에 기대지 않는다
    a, b = FakeDut("a", relay), FakeDut("b", relay)
    g.begin_tc(["a", "b", "c"])
    g.leave("c")                                                    # c 는 TC 를 이미 끝냈다
    t0 = time.monotonic()
    res = run_group(g, [a, b], off_s=0.2)
    assert all(v is None for v in res.values()), res
    assert time.monotonic() - t0 < 5
    assert [on for on, _ in relay.calls] == [False, True]
    assert not any(e.startswith("DROP") for e in g.events)          # 시간 초과로 빠진 게 아니다


def test_R1_둘이_기다리는_중에_세번째가_빠지면_그_즉시_진행한다():
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=30)
    a, b = FakeDut("a", relay), FakeDut("b", relay)
    g.begin_tc(["a", "b", "c"])
    ta, ra = spawn(g.acc_blink, a, 0.2)
    tb, rb = spawn(g.acc_blink, b, 0.2)
    time.sleep(0.4)
    assert relay.calls == []                                        # 아직 c 를 기다린다
    g.leave("c")
    ta.join(10); tb.join(10)
    assert not ta.is_alive() and not tb.is_alive()
    assert "e" not in ra and "e" not in rb, (ra, rb)
    assert [on for on, _ in relay.calls] == [False, True]


def test_R1_주말_XVD017_재현_3회째에_한_대가_빠져도_나머지는_10회를_다_한다():
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=30)
    duts = {n: FakeDut(n, relay) for n in "abc"}
    g.begin_tc(list(duts))
    done = {n: 0 for n in duts}
    errs = {}

    def tc(n):
        try:
            for i in range(10):
                duts[n].was_off = False
                duts[n].blind = (n == "c" and i == 2)               # c 는 3회째에 ACC Remove 를 못 본다(재부팅 중)
                g.acc_blink(duts[n], 0.05)
                done[n] += 1
        except BaseException as e:                                  # noqa: BLE001
            errs[n] = e
        finally:
            g.leave(n)                                              # run_group 의 work() 가 하는 일
    ths = [threading.Thread(target=tc, args=(n,), daemon=True) for n in duts]
    t0 = time.monotonic()
    for t in ths:
        t.start()
    for t in ths:
        t.join(40)
        assert not t.is_alive(), "데드락"
    assert done == {"a": 10, "b": 10, "c": 2}, (done, errs)
    assert isinstance(errs.get("c"), InfraError) and "a" not in errs and "b" not in errs
    assert time.monotonic() - t0 < 25                               # 30초 시간 초과를 기다리지 않았다
    assert [on for on, _ in relay.calls] == [False, True] * 10
    assert relay.is_on and not g.is_off


def test_R2_R3_늦은_기기만_빼고_진행하고_뒤늦게_오면_그_기기만_InfraError():
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=0.6)
    duts = [FakeDut("a", relay), FakeDut("b", relay), FakeDut("c", relay)]
    g.begin_tc(["a", "b", "c"])
    res = run_group(g, duts, off_s=0.2, start_delays={"c": 2.0})    # c 는 2초 뒤에야 온다
    assert res["a"] is None and res["b"] is None, res
    assert isinstance(res["c"], InfraError) and "이 기기 없이" in str(res["c"])
    assert [on for on, _ in relay.calls] == [False, True]           # c 때문에 전원을 또 건드리지 않는다
    assert relay.is_on and not g.is_off
    assert any(e.startswith("DROP") for e in g.events)


def test_R2_두번째_회차에서_늦어도_같은_규칙이다():
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=0.6)
    duts = {n: FakeDut(n, relay) for n in "abc"}
    g.begin_tc(list(duts))
    assert all(v is None for v in run_group(g, list(duts.values()), off_s=0.1).values())
    for d in duts.values():
        d.was_off = False
    res = run_group(g, list(duts.values()), off_s=0.1, start_delays={"b": 2.0})
    assert res["a"] is None and res["c"] is None and isinstance(res["b"], InfraError), res
    assert any("DROP b" in e for e in g.events)                     # 이름으로 기록된다
    assert relay.is_on and not g.is_off


def test_R5_혼자_남아도_진행한다():
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=30)
    g.begin_tc(["a", "b", "c"])
    g.leave("b"); g.leave("c")
    res = run_group(g, [FakeDut("a", relay)], off_s=0.1)
    assert res == {"a": None}
    assert [on for on, _ in relay.calls] == [False, True]


def test_R4_전원_조작이_실패하면_모인_기기_전부_InfraError_이고_전원은_켜져_있다():
    relay = FakeRelay(fail_off=True)
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=30)
    g.begin_tc(["a", "b", "c"])
    g.leave("c")
    res = run_group(g, [FakeDut("a", relay), FakeDut("b", relay)], off_s=0.1)
    assert all(isinstance(v, InfraError) for v in res.values()), res
    assert relay.is_on and not g.is_off


def test_빠진_기기는_다음_TC_에서_다시_참여한다():
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=30)
    duts = [FakeDut(n, relay) for n in "abc"]
    g.begin_tc(["a", "b", "c"])
    g.leave("c")
    assert all(v is None for v in run_group(g, duts[:2], off_s=0.1).values())
    for d in duts:
        d.was_off = False
    g.begin_tc(["a", "b", "c"])                                     # 새 TC: 모임 지점을 새로 만든다
    res = run_group(g, duts, off_s=0.1)
    assert all(v is None for v in res.values()), res
    assert [on for on, _ in relay.calls] == [False, True, False, True]


def test_excluded_member_is_not_counted():
    relay = FakeRelay()
    g = GroupSync(relay, 1, "ch1", barrier_timeout_s=5)
    duts = [FakeDut("a", relay), FakeDut("b", relay)]               # 한 대는 탈락
    g.begin_tc(2)
    res = run_group(g, duts, off_s=0.2)
    assert all(v is None for v in res.values()), res
    assert [on for on, _ in relay.calls] == [False, True]


def test_two_consecutive_tcs_reuse_group():
    relay = FakeRelay()
    g = GroupSync(relay, 2, "ch2", barrier_timeout_s=5)
    duts = [FakeDut(f"d{i}", relay) for i in range(3)]
    for _ in range(2):
        for d in duts:
            d.was_off = False
        g.begin_tc(3)
        res = run_group(g, duts, off_s=0.2)
        assert all(v is None for v in res.values()), res
    assert [on for on, _ in relay.calls] == [False, True, False, True]


def test_adbdut_refuses_acc_without_group():
    class Src:
        def now(self): return 0.0
        def next_line(self, t): return None
    d = AdbDut(DutConfig(name="solo"), Src(), relay=None, group=None)
    with pytest.raises(InfraError) as e:
        d.do_action("ACC_BLINK:5")
    assert "채널" in str(e.value)
