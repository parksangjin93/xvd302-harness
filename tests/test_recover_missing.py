"""
tools/recover_missing.py 단위 시험. 실기기/PDU 없음.

  python -m pytest tests/test_recover_missing.py --noconftest -p no:cacheprovider -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import recover_missing as rm                                  # noqa: E402

RAW = {
    "defaults": {"product": "XVD"},
    "duts": [
        {"name": "a", "serial": "A", "pdu_channel": 1, "vcc_channel": 2, "group": "ch1"},
        {"name": "b", "serial": "B", "pdu_channel": 1, "vcc_channel": 2, "group": "ch1"},
        {"name": "c", "serial": "C", "pdu_channel": 3, "vcc_channel": 4, "group": "ch2"},
    ],
}
PCFG = {"allowed_channels": [1, 2, 3, 4], "recovery": {"vcc_off_s": 7, "acc_pre_s": 5, "boot_wait_s": 30}}


class FakeGroup:
    made: list = []

    def __init__(self, name, acc, vcc, fail=False):
        self.args, self.fail = (name, acc, vcc), fail
        FakeGroup.made.append(self)

    def recover(self, off_s, pre_s):
        if self.fail:
            raise RuntimeError("PDU 응답 없음")
        self.called = (off_s, pre_s)
        return f"RECOVER {self.args[0]}"


def run(online, chans=None, back=(), **kw):
    FakeGroup.made = []
    logs: list[str] = []
    chans = chans or {c: {"on": True} for c in (1, 2, 3, 4)}
    rc = rm.recover(rm.load_groups(RAW), kw.pop("pcfg", PCFG), online_fn=lambda: set(online),
                    make_group=kw.pop("make_group", FakeGroup), channels_fn=lambda: chans, log=logs.append,
                    wait_fn=lambda serials, t: [s for s in serials if s not in back], **kw)
    return rc, logs


def test_그룹별_채널과_시리얼을_읽는다():
    g = rm.load_groups(RAW)
    assert g == {"ch1": {"acc": 1, "vcc": 2, "serials": ["A", "B"]}, "ch2": {"acc": 3, "vcc": 4, "serials": ["C"]}}
    assert rm.missing_by_group(g, {"A", "C"}) == {"ch1": ["B"]}


def test_그룹_안에서_채널이_다르면_거부한다():
    bad = {"duts": RAW["duts"] + [{"name": "d", "serial": "D", "pdu_channel": 3, "vcc_channel": 2, "group": "ch1"}]}
    with pytest.raises(ValueError):
        rm.load_groups(bad)
    with pytest.raises(ValueError):
        rm.load_groups({"duts": [{"name": "e", "serial": "E", "pdu_channel": 1, "vcc_channel": 1, "group": "g"}]})


def test_전부_붙어_있으면_전원을_건드리지_않는다():
    rc, logs = run({"A", "B", "C"})
    assert rc == 0 and FakeGroup.made == []


def test_빠진_기기가_있는_그룹만_콜드부트한다():
    rc, logs = run({"A", "C"}, back={"B"})
    assert rc == 0
    assert [g.args for g in FakeGroup.made] == [("ch1", 1, 2)]
    assert FakeGroup.made[0].called == (7.0, 5.0)           # duts.yaml recovery 값을 쓴다
    assert any("B OK" in x for x in logs)


def test_콜드부트_뒤에도_안_돌아오면_1():
    rc, logs = run({"A", "C"}, back=set())
    assert rc == 1 and any("B 실패" in x for x in logs)


def test_dry_run_은_전원을_조작하지_않는다():
    rc, logs = run({"A"}, dry_run=True)
    assert rc == 1 and FakeGroup.made == []
    assert sum("dry-run" in x for x in logs) == 2


def test_채널이_꺼져_있으면_그_그룹은_건드리지_않는다():
    chans = {1: {"on": True}, 2: {"on": False}, 3: {"on": True}, 4: {"on": True}}
    rc, logs = run({"A", "C"}, chans=chans)
    assert rc == 2 and FakeGroup.made == []


def test_허용_채널_밖이면_건드리지_않는다():
    rc, logs = run({"A", "B"}, pcfg={**PCFG, "allowed_channels": [1, 2]})
    assert rc == 2 and FakeGroup.made == []


def test_PDU_실패는_2_이고_다른_그룹은_계속한다():
    def mk(name, acc, vcc):
        return FakeGroup(name, acc, vcc, fail=(name == "ch1"))
    rc, logs = run(set(), back={"C"}, make_group=mk)
    assert rc == 2
    assert [g.args[0] for g in FakeGroup.made] == ["ch1", "ch2"]
    assert any("C OK" in x for x in logs)


def test_wait_back_은_돌아온_기기를_뺀다():
    t = {"now": 0.0}
    seq = [set(), {"A"}, {"A"}]
    lost = rm.wait_back(["A", "B"], 15, poll_s=10, online_fn=lambda: seq.pop(0) if seq else {"A"},
                        sleep=lambda s: t.__setitem__("now", t["now"] + s), clock=lambda: t["now"])
    assert lost == ["B"]
