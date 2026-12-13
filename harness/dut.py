"""
DUT 추상화 (adb).

테스트 코드는 Dut 인터페이스만 쓴다. verdict.py 는 CRX 하네스와 같은 파일이다.

CRX 와 다른 점
  - 로그인이 없다. adb 가 바로 root 셸이다.
  - 전원 자극은 PDU 의 ACC 와 VCC(B+) 채널(2026-11-24 재배선부터). 콜드부트는 POWER_CYCLE:<초>.
  - **한 PDU 채널에 3대가 묶여 있다.** ACC 를 끊으면 같은 채널의 3대가 같이 꺼진다.
    그래서 ACC 자극은 DUT 단위가 아니라 채널 그룹 단위다. 지금은 그룹 조율이 아직
    없어 ACC 계열 자극은 InfraError 로 막아 둔다(아래 _need_power).
  - ACC 를 끊었을 때 꺼지는지 Guard 모드로 가는지는 **설정에 달려 있다**.
    소스(MicomThread.cpp): ACC OFF 후 DELAYED_GUARD_MODE 초가 지나면 Guard, Guard 에서
    GUARD_MODE_TIMEOUT 초가 지나면 LowPower(종료). 6대는 DELAYED_GUARD_MODE=0,
    GUARD_MODE_TIMEOUT=86400 이라 Guard 로만 갔다
    (ACC Remove -> Active->Guard -> ACC Detect -> Guard->Active, 재부팅 없음).
    설정이 다르면 같은 자극이 종료 시퀀스를 탄다. ACC 자극 TC 는 전제 설정(XVD-005)을 먼저 확인할 것.
"""

from __future__ import annotations

import re
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from .logsource import LogSource


class DutTimeout(Exception):
    """기대한 이벤트가 시간 내에 발생하지 않음 -> FW 결함 후보"""


class InfraError(Exception):
    """adb/PDU/케이블 등 장비 문제 -> 테스트 실패로 집계하지 않는다"""


@dataclass
class DutConfig:
    name: str = "xvd1"
    product: str = "XVD"
    serial: str = ""                   # adb 시리얼

    boot_done_pattern: str = r"\(LogWriter\) BOOT"
    boot_timeout_s: float = 240.0
    shutdown_pattern: str = r"\(LogWriter\) SHUTDOWN"
    shutdown_timeout_s: float = 150.0
    default_timeout_s: float = 60.0
    app_process: str = "dr_app"

    # PDU. 한 채널에 3대가 묶여 있다. group 이 같은 DUT 는 전원을 같이 쓴다.
    pdu_channel: int = 0
    pdu_alias: str = ""
    group: str = ""

    acc_remove_pattern: str = r"\(MICOM\) ACC Remove"
    acc_detect_pattern: str = r"\(MICOM\) ACC Detect"
    acc_timeout_s: float = 30.0

    action_overrides: dict = field(default_factory=dict)


class Dut(ABC):
    def __init__(self, cfg: DutConfig, source: LogSource):
        self.cfg = cfg
        self.source = source
        self._last_action_t: float = 0.0
        self.no_stimulus: bool = False
        # 자극 실행 중에 지나간 로그. 자극이 확인용으로 소비한 줄을 CHECK 가 다시 볼 수 있어야 한다.
        self.action_buf: list = []
        self._recording: bool = False

    @property
    def last_action_t(self) -> float:
        """TIMEOUT_FROM=ACTION 의 기준 시각"""
        return self._last_action_t

    @abstractmethod
    def do_action(self, action: str) -> None: ...

    def mark_action_done(self) -> None:
        self._last_action_t = self.source.now()


class OfflineDut(Dut):
    """
    캡처된 로그로 판정식을 검증한다. 자극은 실행하지 않고 이벤트가 이미 일어난
    지점을 찾는다.

    앵커 줄은 소비하지 않고 되돌려 놓는다. CRX 하네스는 '앵커가 CHECK 대상과 겹치면
    안 된다'는 규칙으로 막았지만, 여기서는 앵커 줄을 CHECK 가 그대로 볼 수 있다.
    """

    ANCHORS = {
        "ACC_BLINK": r"\(MICOM\) ACC Remove",
        "ACC_CYCLE": r"\(MICOM\) ACC Remove",
        # 정상 종료(FOTA/ACC)는 'MAIN::SHUTDOWN' 이 먼저, 셸 reboot 은 그게 없고 새 부팅의
        # 'PRE BOOT' 줄이 첫 표식이다. 둘 중 먼저 나오는 줄을 자극 시작점으로 본다.
        "REBOOT": r"MAIN::SHUTDOWN|-------- PRE BOOT",
        "HARD_REBOOT": r"MAIN::SHUTDOWN|-------- PRE BOOT",
    }

    def do_action(self, action: str) -> None:
        pat = self.ANCHORS.get(action.split(":")[0].strip().upper())
        if pat is None:
            self.mark_action_done()
            return
        rx = re.compile(pat)
        while True:
            line = self.source.next_line(0)
            if line is None:
                raise DutTimeout(f"로그에서 자극 지점을 못 찾음: {action} ({pat})")
            if rx.search(line.text):
                self._last_action_t = line.t
                if hasattr(self.source, "_i"):
                    self.source._i -= 1          # noqa: SLF001  앵커 줄을 CHECK 에 돌려준다
                return


class AdbDut(Dut):
    """adb 로 로그를 읽고 셸을 실행한다. 전원 자극은 PduController 가 있을 때만."""

    def __init__(self, cfg: DutConfig, source, relay=None, group=None):
        super().__init__(cfg, source)
        self.relay = relay
        self.group = group          # GroupSync. ACC 자극은 그룹 없이는 거부한다.
        self.src = source

    # ---- 셸 ---------------------------------------------------------------
    def shell(self, cmd: str, timeout: float = 30, check: bool = True) -> tuple[int, str]:
        """기기에서 명령을 실행한다. (종료코드, 출력). exec-out 이라 pty 가 없다."""
        wrapped = f"{cmd}; echo __RC__$?"
        try:
            r = subprocess.run(["adb", "-s", self.cfg.serial, "exec-out", wrapped],
                               capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise InfraError(f"[{self.cfg.name}] 셸 타임아웃({timeout}s): {cmd}") from e
        text = (r.stdout + r.stderr).decode("utf-8", errors="replace")
        m = re.search(r"__RC__(\d+)\s*$", text)
        rc = int(m.group(1)) if m else -1
        out = text[: m.start()] if m else text
        if check and rc != 0:
            raise InfraError(f"[{self.cfg.name}] 셸 실패 rc={rc}: {cmd}\n{out[:300]}")
        return rc, out

    # ---- 로그 대기 ----------------------------------------------------------
    def wait_log(self, pattern: str, timeout: float) -> float:
        """패턴이 나올 때까지 로그를 읽는다. 지나간 줄은 action_buf 에 보관한다."""
        rx = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = self.source.next_line(0.5)
            if line is None:
                continue
            if self._recording:
                self.action_buf.append(line)
            if rx.search(line.text):
                return line.t
        raise DutTimeout(f"[{self.cfg.name}] 패턴 미검출 ({timeout:.0f}s): {pattern}")

    def wait_boot(self) -> float:
        return self.wait_log(self.cfg.boot_done_pattern, self.cfg.boot_timeout_s)

    # ---- 자극 ---------------------------------------------------------------
    def do_action(self, action: str) -> None:
        drained = self.src.drain() if hasattr(self.src, "drain") else 0
        if drained:
            self.action_buf = []
        name, _, arg = action.partition(":")
        name = name.strip().upper()
        sub = (self.cfg.action_overrides or {}).get(name)
        if sub:
            name, _, arg = str(sub).partition(":")
            name = name.strip().upper()

        self._recording = True
        try:
            if name == "SHELL":
                self.shell(arg, check=False)
            elif name == "WAIT":
                time.sleep(float(arg))
            elif name == "REBOOT":
                self.reboot()
            elif name == "ACC_BLINK":
                self.acc_blink(float(arg or 20))
            elif name == "POWER_CYCLE":
                self.power_cycle(float(arg or 10))
            elif name == "VCC_BLINK":
                self.vcc_blink(float(arg or 10))
            elif name == "ACC_SHUTDOWN":
                self.acc_shutdown(float(arg or 60))
            elif name == "ACC_CYCLE":
                raise InfraError(
                    "ACC_CYCLE 은 아직 구현되지 않았습니다. 콜드부트는 POWER_CYCLE:<초>, "
                    "ACC 만 끊었다 켜는 것은 ACC_BLINK:<초> 를 쓰세요.")
            else:
                raise InfraError(f"알 수 없는 ACTION: {action}")
        finally:
            self._recording = False
        self.mark_action_done()

    def reboot(self) -> None:
        """셸 reboot 후 재기동(BOOT 로그)까지 기다린다. 전원 장치가 필요 없다."""
        try:
            self.shell("sync; reboot", check=False, timeout=15)
        except InfraError as e:
            # 2026-11-30: 새 FW(4.14 커널 빌드)에서는 이 명령이 15초 안에 안 돌아올 때가 있다(주말 54회차 중 17건이
            # '설정 원복 실패: 셸 타임아웃'으로 INFRA 가 됐다. 기기는 정상으로 재부팅됐다). 타임아웃이면 adb 프로세스를
            # 우리가 죽인 것이라 reboot 까지 갔는지 알 수 없으므로, reboot 만 한 번 더 보내고 부팅을 기다린다.
            # 정말 재부팅이 안 됐으면 아래 wait_boot 가 시간 초과로 알려 준다.
            if "셸 타임아웃" not in str(e):
                raise
            try:
                self.shell("reboot", check=False, timeout=15)
            except InfraError:
                pass
        # adb 가 끊기고 새 부팅 파일에서 BOOT 가 나올 때까지 기다린다.
        self.wait_boot()

    def _need_power(self) -> None:
        if self.relay is None:
            raise InfraError("전원 컨트롤러가 구성되지 않음 (ACC 자극 불가). "
                             "시리얼-PDU 채널 대응표가 필요합니다.")

    def acc_blink(self, off_s: float) -> None:
        """
        ACC 를 off_s 초 끊었다 다시 넣는다. 설정이 Guard 로 가는 값(GUARD_MODE_TIMEOUT 이
        off_s 보다 김)이면 재부팅 없이 Guard->Active 로 돌아온다. 그렇지 않으면 종료 시퀀스를
        타므로 이 메서드의 acc_detect 대기(재부팅 없는 복귀)가 맞지 않는다 - 전제 설정을
        먼저 확인하고 호출할 것.

        ★ 같은 PDU 채널의 3대가 함께 영향을 받는다. 그래서 그룹(GroupSync) 없이는 거부한다.
          run_group.py 로 같은 채널의 DUT 들을 함께 돌릴 때만 쓸 수 있다.
        """
        if self.group is None:
            raise InfraError(
                f"{self.cfg.name}: ACC 자극은 같은 PDU 채널의 3대에 모두 영향을 줍니다. "
                "run_group.py 로 채널 그룹 단위로 실행하세요 (단독 실행 불가).")
        self.group.acc_blink(self, off_s)

    def acc_shutdown(self, off_s: float) -> None:
        """ACC 를 off_s 초 끊어 종료시키고 다시 넣어 BOOT 를 기다린다(그룹 단위). 종료하는 설정에서만 쓴다."""
        if self.group is None:
            raise InfraError(
                f"{self.cfg.name}: ACC_SHUTDOWN 은 같은 PDU 채널의 3대에 모두 영향을 줍니다. "
                "run_group.py 로 채널 그룹 단위로 실행하세요 (단독 실행 불가).")
        self.group.acc_shutdown(self, off_s)

    def power_cycle(self, off_s: float) -> None:
        """
        콜드부트 (2026-11-24 VCC 채널 추가 후). 그룹 단위로 한 번만
        ACC OFF -> (정상 종료 대기) -> VCC OFF -> off_s -> VCC ON -> ACC ON 을 하고 BOOT 를 기다린다.
        B+ 가 끊기므로 녹화 중 파일이 깨질 수 있다. 같은 그룹 3대가 함께 꺼진다.
        """
        if self.group is None:
            raise InfraError(
                f"{self.cfg.name}: POWER_CYCLE 은 같은 PDU 채널의 3대에 모두 영향을 줍니다. "
                "run_group.py 로 채널 그룹 단위로 실행하세요 (단독 실행 불가).")
        self.group.power_cycle(self, off_s)

    def vcc_blink(self, off_s: float) -> None:
        """B+ 소실 자극: ACC 는 켠 채 그룹 VCC 만 off_s 초 끊었다 다시 넣고 BOOT 를 기다린다(그룹 단위)."""
        if self.group is None:
            raise InfraError(
                f"{self.cfg.name}: VCC_BLINK 는 같은 PDU 채널의 3대에 모두 영향을 줍니다. "
                "run_group.py 로 채널 그룹 단위로 실행하세요 (단독 실행 불가).")
        self.group.vcc_blink(self, off_s)
