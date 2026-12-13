"""
2026-11-24 PDU 재배선(CH1 ACC/CH2 VCC = ch1, CH3 ACC/CH4 VCC = ch2) 설정 안전장치 시험 (실장비 없음).

실행: python -m pytest tests/test_pdu_wiring.py --noconftest -p no:cacheprovider -v
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import run_group                                             # noqa: E402
from harness.pdu import DEFAULT_ALLOWED_CHANNELS            # noqa: E402

RAW = yaml.safe_load((ROOT / "config" / "duts.yaml").read_text(encoding="utf-8"))


def test_config_matches_wiring():
    g1 = run_group.pick_members(RAW, "ch1")
    g2 = run_group.pick_members(RAW, "ch2")
    assert {m["serial"] for m in g1} == {"0011280", "0011389", "0013567"}
    assert {m["serial"] for m in g2} == {"0010506", "0011868", "0014540"}
    assert {(m["pdu_channel"], m["vcc_channel"]) for m in g1} == {(1, 2)}
    assert {(m["pdu_channel"], m["vcc_channel"]) for m in g2} == {(3, 4)}
    assert RAW["pdu"]["allowed_channels"] == [1, 2, 3, 4]


def test_code_allows_only_ch1_to_4():
    assert DEFAULT_ALLOWED_CHANNELS == frozenset({1, 2, 3, 4})


def test_missing_vcc_channel_is_refused():
    """옛 배선 기준 설정(vcc_channel 없음)은 실행을 거부해야 한다."""
    raw = copy.deepcopy(RAW)
    for d in raw["duts"]:
        d.pop("vcc_channel", None)
    with pytest.raises(SystemExit, match="vcc_channel"):
        run_group.pick_members(raw, "ch2")


def test_acc_equals_vcc_is_refused():
    raw = copy.deepcopy(RAW)
    for d in raw["duts"]:
        if d["group"] == "ch1":
            d["vcc_channel"] = d["pdu_channel"]
    with pytest.raises(SystemExit, match="같습니다"):
        run_group.pick_members(raw, "ch1")


def test_old_4units_config_is_disabled():
    """옛 배선 기준 4대 설정은 이름을 바꿔 막아 두었다(실수로 --dut-config 로 쓰지 않게)."""
    assert not (ROOT / "artifacts" / "duts_4units.yaml").exists()
