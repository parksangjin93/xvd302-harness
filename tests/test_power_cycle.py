"""
2단계(POWER_CYCLE)·3단계(adb 자동 복구) 단위 시험. 실기기/PDU 없음.

  python -m pytest tests/test_power_cycle.py --noconftest -p no:cacheprovider -v
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import run_group                                             # noqa: E402
from harness.dut import DutConfig, InfraError               # noqa: E402
from harness.group import GroupSync                         # noqa: E402

ACC, VCC = 3, 4


class ChRelay:
    """채널별 상태와 호출 순서를 기록한다."""

    def __init__(self, fail_on: set | None = None):
        self.calls: list[tuple[int, bool]] = []
        self.state = {ACC: True, VCC: True}
        self.fail_on = fail_on or set()

    def set(self, ch: int, on: bool) -> None:
        if (ch, on) in self.fail_on:
            self.fail_on.discard((ch, on))          # 한 번만 실패
            raise RuntimeError(f"PDU 응답 없음 CH{ch} {on}")
        self.calls.append((ch, on))
        self.state[ch] = on


class BootDut:
    def __init__(self, name, see_remove=True):
        self.cfg = DutConfig(name=name, acc_timeout_s=0.2)
        self.booted = 0
        self.see_remove = see_remove
        self.waited: list[str] = []

    def wait_log(self, pattern, timeout):
        self.waited.append(pattern)
        if not self.see_remove:
            raise TimeoutError(pattern)
        return 0.0

    def wait_boot(self):
        self.booted += 1
        return 0.0


def group(relay, **kw):
    return GroupSync(relay, ACC, "ch2", barrier_timeout_s=5, vcc_channel=VCC,
                     pc_pre_s=0.01, settle_s=0.01, **kw)


def run_threads(fn, duts):
    out = {}

    def work(d):
        try:
            fn(d)
            out[d.cfg.name] = None
        except BaseException as e:                              # noqa: BLE001
            out[d.cfg.name] = e
    ths = [threading.Thread(target=work, args=(d,), daemon=True) for d in duts]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=10)
        assert not t.is_alive(), "데드락"
    return out


def test_power_cycle_order_and_once_per_group():
    r = ChRelay()
    g = group(r)
    duts = [BootDut(f"d{i}") for i in range(3)]
    g.begin_tc(3)
    res = run_threads(lambda d: g.power_cycle(d, 0.01), duts)
    assert all(v is None for v in res.values()), res
    # ACC OFF -> VCC OFF -> ACC ON -> VCC ON (VCC 마지막), 그룹당 한 번
    assert r.calls == [(ACC, False), (VCC, False), (ACC, True), (VCC, True)]
    assert all(d.booted == 1 for d in duts)
    assert r.state == {ACC: True, VCC: True}


def test_power_cycle_failure_still_restores_power():
    r = ChRelay(fail_on={(VCC, True)})          # VCC ON 이 한 번 실패
    g = group(r)
    duts = [BootDut(f"d{i}") for i in range(3)]
    g.begin_tc(3)
    res = run_threads(lambda d: g.power_cycle(d, 0.01), duts)
    assert all(isinstance(v, Exception) for v in res.values())
    assert r.state == {ACC: True, VCC: True}, r.calls   # ensure_on 이 VCC, ACC 를 다시 올렸다
    # 복구 순서: ACC 를 먼저, VCC 를 나중에 올린다 (VCC 마지막)
    tail = [c for c in r.calls if c[1]]
    assert tail.index((ACC, True)) < tail.index((VCC, True))


def test_power_cycle_without_vcc_is_refused():
    g = GroupSync(ChRelay(), ACC, "ch2", barrier_timeout_s=5)
    g.begin_tc(1)
    with pytest.raises(InfraError, match="vcc_channel"):
        g.power_cycle(BootDut("d0"), 0.01)


def test_recover_order():
    r = ChRelay()
    g = group(r)
    g.recover(off_s=0.01, pre_s=0.01)
    assert r.calls == [(ACC, False), (VCC, False), (ACC, True), (VCC, True)]


def _member(serial):
    ev = SimpleNamespace(items=[])
    ev.emit = lambda kind, **kw: ev.items.append((kind, kw))
    return SimpleNamespace(cfg=SimpleNamespace(serial=serial, name=f"xvd_{serial}"), ev=ev,
                           alive=True, infra_streak=1)


def test_recover_group_revives_lost_member(monkeypatch):
    r = ChRelay()
    g = group(r)
    a, b = _member("A"), _member("B")
    online = {"A": True, "B": False}
    monkeypatch.setattr(run_group, "adb_online", lambda s, timeout=8.0: online[s])

    def fake_recover(off_s, pre_s):
        online["B"] = True                     # 콜드부트 뒤 B 가 돌아온다
        return GroupSync.recover(g, off_s=0.01, pre_s=0.01)
    monkeypatch.setattr(g, "recover", fake_recover)
    results = {"xvd_A": {"outcome": "passed", "reason": ""}, "xvd_B": {"outcome": "failed", "reason": "x"}}
    state = {"count": 0, "events": []}
    rec = {"adb_wait_s": 0, "boot_wait_s": 1, "max_per_run": 3, "settle_uptime_s": 30}
    # 복구 뒤 그룹 전체(A, B)의 uptime 이 30초를 넘을 때까지 기다린다
    up = {"A": [5, 20, 31], "B": [None, 12, 40]}
    asked = []

    def fake_uptime(s, timeout=8.0):
        asked.append(s)
        return up[s].pop(0) if len(up[s]) > 1 else up[s][0]
    monkeypatch.setattr(run_group, "adb_uptime", fake_uptime)
    monkeypatch.setattr(run_group.time, "sleep", lambda s: None)
    run_group.recover_group(g, [a, b], [a, b], results, "XVD-010", rec, state)
    assert set(asked) == {"A", "B"} and up == {"A": [31], "B": [40]}
    assert state["count"] == 1
    assert b.alive and b.infra_streak == 0
    assert results["xvd_B"]["recovered"] is True and "콜드부트" in results["xvd_B"]["reason"]
    assert "recovered" not in results["xvd_A"]
    assert r.calls == [(ACC, False), (VCC, False), (ACC, True), (VCC, True)]
    assert any(k == "power_recovery" for k, _ in a.ev.items)


def test_wait_settled_times_out_and_zero_skips(monkeypatch):
    a = _member("A")
    calls = []
    monkeypatch.setattr(run_group, "adb_uptime", lambda s, timeout=8.0: calls.append(s))   # 항상 None
    monkeypatch.setattr(run_group.time, "sleep", lambda s: None)
    assert run_group.wait_settled([a], 0, 10) == [] and calls == []       # 0 이면 묻지도 않는다
    assert run_group.wait_settled([a], 90, 0) == [a]                      # 못 읽으면 시간 초과로 남는다


def test_recover_group_respects_max(monkeypatch):
    g = group(ChRelay())
    b = _member("B")
    monkeypatch.setattr(run_group, "adb_online", lambda s, timeout=8.0: False)
    state = {"count": 3, "events": []}
    run_group.recover_group(g, [b], [b], {}, "XVD-010", {"adb_wait_s": 0, "max_per_run": 3}, state)
    assert state["count"] == 3 and b.alive is False      # 더 복구하지 않고 뺀다


def test_recover_group_noop_when_all_online(monkeypatch):
    r = ChRelay()
    g = group(r)
    a = _member("A")
    monkeypatch.setattr(run_group, "adb_online", lambda s, timeout=8.0: True)
    state = {"count": 0, "events": []}
    run_group.recover_group(g, [a], [a], {}, "XVD-001", {"adb_wait_s": 0}, state)
    assert state["count"] == 0 and r.calls == []


def test_vcc_blink_keeps_acc_on_and_cuts_vcc_once():
    r = ChRelay()
    g = group(r)
    duts = [BootDut(f"d{i}") for i in range(3)]
    g.begin_tc(3)
    res = run_threads(lambda d: g.vcc_blink(d, 0.01), duts)
    assert all(v is None for v in res.values()), res
    assert r.calls == [(VCC, False), (VCC, True)]          # ACC 는 건드리지 않는다
    assert all(d.booted == 1 for d in duts)
    assert r.state == {ACC: True, VCC: True}


def test_vcc_blink_failure_restores_vcc():
    r = ChRelay(fail_on={(VCC, True)})
    g = group(r)
    duts = [BootDut(f"d{i}") for i in range(2)]
    g.begin_tc(2)
    res = run_threads(lambda d: g.vcc_blink(d, 0.01), duts)
    assert all(isinstance(v, Exception) for v in res.values())
    assert r.state == {ACC: True, VCC: True}

def test_acc_shutdown_cuts_acc_only_and_waits_boot():
    r = ChRelay()
    g = group(r)
    duts = [BootDut(f"d{i}") for i in range(3)]
    g.begin_tc(3)
    res = run_threads(lambda d: g.acc_shutdown(d, 0.01), duts)
    assert all(v is None for v in res.values()), res
    assert r.calls == [(ACC, False), (ACC, True)]          # VCC 는 건드리지 않는다, 그룹당 한 번
    assert all(d.booted == 1 for d in duts)
    # ACC Remove 는 확인하지만 ACC Detect 는 기다리지 않는다(재부팅하므로 BOOT 를 기다린다)
    assert all(d.waited == [d.cfg.acc_remove_pattern] for d in duts)


def test_acc_shutdown_without_acc_remove_restores_power_and_fails():
    r = ChRelay()
    g = group(r)
    duts = [BootDut("d0"), BootDut("d1", see_remove=False)]
    g.begin_tc(2)
    res = run_threads(lambda d: g.acc_shutdown(d, 0.01), duts)
    assert isinstance(res["d1"], InfraError) and "ACC" in str(res["d1"])
    assert r.state[ACC] is True                            # 끊은 전원은 다시 올린다
    assert duts[1].booted == 0
