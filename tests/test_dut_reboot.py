"""
AdbDut.reboot 단위 시험 (2026-11-30).

실행: python -m pytest tests/test_dut_reboot.py --noconftest -v
"""

from __future__ import annotations

import pytest

from harness.dut import AdbDut, DutTimeout, InfraError


def make(shell, wait_boot):
    d = object.__new__(AdbDut)          # adb/로그 소스 없이 reboot 만 본다
    d.shell = shell
    d.wait_boot = wait_boot
    return d


def test_정상이면_명령_한_번_보내고_부팅을_기다린다():
    calls, waited = [], []
    d = make(lambda cmd, check=True, timeout=30: calls.append(cmd) or (0, ""), lambda: waited.append(1) or 1.0)
    d.reboot()
    assert calls == ["sync; reboot"] and waited == [1]


def test_명령이_타임아웃이면_reboot_만_다시_보내고_부팅을_기다린다():
    calls, waited = [], []

    def shell(cmd, check=True, timeout=30):
        calls.append(cmd)
        if cmd == "sync; reboot":
            raise InfraError("[xvd_0013567] 셸 타임아웃(15s): sync; reboot")
        return 0, ""
    d = make(shell, lambda: waited.append(1) or 1.0)
    d.reboot()                                      # INFRA 로 끝나지 않는다
    assert calls == ["sync; reboot", "reboot"] and waited == [1]


def test_다시_보낸_reboot_도_타임아웃이어도_부팅은_기다린다():
    waited = []

    def shell(cmd, check=True, timeout=30):
        raise InfraError(f"[x] 셸 타임아웃(15s): {cmd}")
    d = make(shell, lambda: waited.append(1) or 1.0)
    d.reboot()
    assert waited == [1]


def test_타임아웃이_아닌_오류는_그대로_올린다():
    def shell(cmd, check=True, timeout=30):
        raise InfraError("[x] adb 실행 불가")
    d = make(shell, lambda: 1.0)
    with pytest.raises(InfraError):
        d.reboot()


def test_재부팅이_실제로_안_됐으면_부팅_대기_시간_초과로_알린다():
    def shell(cmd, check=True, timeout=30):
        raise InfraError(f"[x] 셸 타임아웃(15s): {cmd}")

    def wait_boot():
        raise DutTimeout("[x] 패턴 미검출 (240s): BOOT")
    d = make(shell, wait_boot)
    with pytest.raises(DutTimeout):
        d.reboot()
