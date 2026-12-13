"""
run_group.run_member_tc 의 setting_guard 적용 시험 (가짜 DUT, 실장비 없음).

실행: python -m pytest tests/test_run_group_guard.py --noconftest -p no:cacheprovider -v
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import run_group                                             # noqa: E402
from harness import forbidden as fb                          # noqa: E402
from harness.dut import DutTimeout, InfraError               # noqa: E402
from harness.setting_guard import SETTING_PATH               # noqa: E402
from tests.test_setting_guard import FakeDut                 # noqa: E402

BAK = SETTING_PATH + ".harness_bak"


class Ev:
    def __init__(self):
        self.items = []

    def emit(self, kind, **kw):
        self.items.append((kind, kw))


def member(dut, art):
    art.write_text("", encoding="utf-8")
    return SimpleNamespace(dut=dut, src=SimpleNamespace(artifact=art), ev=Ev(),
                           cfg=SimpleNamespace(name="x"), alive=True)


def case(tags):
    return SimpleNamespace(tc_id="T1", name="t", checks=[1], actions=[], tags=tags)


class Res:
    def __init__(self, passed=True):
        self.passed, self.results, self.absent_hits = passed, [], []

    def report(self):
        return "report"


@pytest.fixture(autouse=True)
def forb():
    run_group.m_forbidden = fb.load(ROOT / "config")
    yield
    run_group.m_forbidden = ([], [])


def test_setting_change_TC_는_끝나고_원복된다(tmp_path, monkeypatch):
    d = FakeDut()

    def stub(dut, c, default_timeout, ev):
        dut.fs[SETTING_PATH] = "CHANGED\n"
        return Res(True)
    monkeypatch.setattr(run_group, "run_tc", stub)
    m = member(d, tmp_path / "syslog.log")
    out = run_group.run_member_tc(m, case(["setting_change"]), 60)
    assert out["outcome"] == "passed", out
    assert d.fs[SETTING_PATH] == "A=1\nB=2\n" and BAK not in d.fs
    assert d.reboots == 1 and m.alive


def test_실패한_TC_도_원복된다(tmp_path, monkeypatch):
    d = FakeDut()

    def stub(dut, c, default_timeout, ev):
        dut.fs[SETTING_PATH] = "CHANGED\n"
        raise DutTimeout("자극 실패")
    monkeypatch.setattr(run_group, "run_tc", stub)
    out = run_group.run_member_tc(member(d, tmp_path / "s.log"), case(["setting_change"]), 60)
    assert out["outcome"] == "failed"
    assert d.fs[SETTING_PATH] == "A=1\nB=2\n" and d.reboots == 1


def test_스냅샷_실패면_TC_를_돌리지_않는다(tmp_path, monkeypatch):
    d = FakeDut(fail_cp=True)
    called = []
    monkeypatch.setattr(run_group, "run_tc", lambda *a, **k: called.append(1) or Res())
    m = member(d, tmp_path / "s.log")
    out = run_group.run_member_tc(m, case(["setting_change"]), 60)
    assert out["outcome"] == "infra" and called == [] and d.reboots == 0
    assert m.alive                                    # 설정은 바뀌지 않았으니 DUT 는 살려 둔다


def test_원복이_확인되지_않으면_infra_이고_DUT_를_뺀다(tmp_path, monkeypatch):
    d = FakeDut(rewrite_on_boot="A=1\nB=2\nC=3\n")

    def stub(dut, c, default_timeout, ev):
        dut.fs[SETTING_PATH] = "CHANGED\n"
        return Res(True)
    monkeypatch.setattr(run_group, "run_tc", stub)
    m = member(d, tmp_path / "s.log")
    out = run_group.run_member_tc(m, case(["setting_change"]), 60)
    assert out["outcome"] == "infra" and "원복 실패" in out["reason"]
    assert m.alive is False and BAK in d.fs


def test_태그가_없으면_셸을_건드리지_않는다(tmp_path, monkeypatch):
    d = FakeDut()
    monkeypatch.setattr(run_group, "run_tc", lambda *a, **k: Res(True))
    out = run_group.run_member_tc(member(d, tmp_path / "s.log"), case(["boot"]), 60)
    assert out["outcome"] == "passed" and d.cmds == [] and d.reboots == 0


def test_복원_재부팅의_SW_FAULT_는_이_TC_의_실패로_잡히지_않는다(tmp_path, monkeypatch):
    d = FakeDut()
    art = tmp_path / "syslog.log"

    def reboot():
        d.reboots += 1
        with art.open("a", encoding="utf-8") as f:   # 셸 reboot 이 남기는 비정상 종료 기록
            f.write("dr: Err (MICOM:1/MicomThread.cpp:3026) PrevShutdown by SW FAULT (drapp crash): 100\n")
    d.reboot = reboot
    monkeypatch.setattr(run_group, "run_tc", lambda *a, **k: Res(True))
    out = run_group.run_member_tc(member(d, art), case(["setting_change"]), 60)
    assert out["outcome"] == "passed", out            # 금지 패턴 검사가 복원보다 먼저 끝났다
    assert d.reboots == 1
