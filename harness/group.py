"""
PDU 채널 그룹 조율.

한 PDU 채널에 DUT 3대가 묶여 있다. ACC 를 끊으면 3대가 같이 반응하므로, ACC 자극은
DUT 단위로 따로 걸 수 없다. 같은 그룹의 DUT 들이 같은 TC 를 같은 순서로 돌다가 ACC 자극
스텝에서 만나고(barrier), 전원은 그룹당 한 번만 조작한다.

  1) 전원 차단 : 모두 도착하면 한 스레드가 relay.set(ch, False)
  2) 각자 '(MICOM) ACC Remove' 를 자기 로그에서 확인
  3) 전원 복구 : 모두 확인을 마치면 off_s 만큼 두었다가 한 스레드가 relay.set(ch, True)
  4) 각자 'ACC Detect' 를 자기 로그에서 확인

어떤 경로로 실패해도 끊은 전원은 반드시 다시 올린다(ensure_on).

2026-11-30 한 대가 빠져도 나머지는 계속한다 (설계안_그룹_이탈_처리_20261130.md, 사용자 결정):
  - R1 기기가 그 TC 를 끝내면(통과·실패·INFRA) run_group 이 leave(name) 을 부른다. 나머지는 그 기기를 안 기다린다.
  - R2 아직 도는 기기가 모임 지점에 barrier_timeout_s(180초) 안에 안 오면 온 기기끼리 진행한다.
  - R3 그렇게 빠진 기기가 뒤늦게 오면 그 기기만 InfraError.
  - R4 전원 조작 자체가 실패하면 모인 기기 전부 InfraError (전원은 ensure_on 으로 복구).
  전원은 여전히 그룹 전체가 같이 끊긴다. 하네스가 빠진 기기의 결과를 기다리지 않을 뿐이다.

2026-11-24 VCC(B+) 채널 추가 (CH1 ACC/CH2 VCC = ch1, CH3 ACC/CH4 VCC = ch2):
  - power_cycle(dut, off_s): 시트 ACTION POWER_CYCLE:<초>. 모두 모이면 한 번만
      ACC OFF -> pre_s 대기(정상 종료 시간) -> VCC OFF -> off_s 대기 -> ACC ON -> 2초 -> VCC ON
    그 뒤 각자 BOOT 를 기다린다. **VCC 를 맨 마지막에 켠다**(2026-11-24 사용자 결정):
    ch2 그룹은 'VCC ON -> ACC ON' 순서로는 부팅하지 않은 적이 있고(ACC 를 더 토글해도 안 됨),
    ACC 가 켜진 상태에서 VCC 를 넣으면 두 그룹 모두 부팅했다.
  - recover(...): TC 와 TC 사이에 adb 가 안 돌아온 기기를 살릴 때 run_group 이 직접 부른다(같은 순서).
  - ensure_on: 같은 이유로 ACC 를 먼저, VCC 를 나중에 올린다.
"""

from __future__ import annotations

import threading
import time

from .dut import InfraError


class RendezvousLate(Exception):
    """그룹이 이 기기 없이 이미 진행했다."""


class Rendezvous:
    """
    그룹 기기들이 전원 조작 직전에 모이는 지점 (2026-11-30, threading.Barrier 대체).

    Barrier 는 만든 뒤에 인원수를 줄일 수 없어서, 한 대가 TC 를 먼저 끝내면(재부팅 중이라 INFRA 등)
    남은 기기들이 그 기기를 기다리다 같이 InfraError 가 됐다(11/27~30 54회차 14건).
    여기서는 기다릴 대상을 도중에 줄일 수 있다.

      wait(name)  : 도착. 올 기기가 다 오면 한 스레드가 action 을 한 번 실행하고 모두 깨운다.
      leave(name) : 이 기기는 더 안 온다(TC 를 끝냈다). 남은 기기가 이미 다 와 있으면 바로 진행한다.
      시간 초과   : 첫 도착부터 timeout_s 가 지나도 안 온 기기가 있으면 온 기기끼리 진행한다.
                    그 뒤에 도착한 기기는 RendezvousLate.

    한 번 진행하면 그때 있던 기기들이 명단(roster)이 된다. 이후 회차는 명단에서 leave 한 기기를 뺀
    나머지를 기다린다. action 이 예외를 내면 그 회차에 모인 기기 모두에게 같은 예외가 간다.
    timeout_s 는 모이는 시간만 잰다(action 이 도는 시간은 포함하지 않는다).
    """

    def __init__(self, parties: int, action, timeout_s: float, on_drop=None):
        self._n = int(parties)
        self._action = action
        self._timeout_s = float(timeout_s)
        self._on_drop = on_drop                 # 시간 초과로 빠진 기기를 알릴 콜백(이름 목록)
        self._cv = threading.Condition()
        self._arrived: set[str] = set()
        self._left: set[str] = set()
        self._roster: set[str] | None = None    # 첫 진행 전에는 None(누구든 올 수 있다)
        self._first_t: float | None = None
        self._gen = 0
        self._running = False
        self._errors: dict[int, BaseException | None] = {}

    def _need(self) -> int:
        if self._roster is None:
            return self._n - len(self._left)
        return len(self._roster - self._left)

    def leave(self, name: str) -> None:
        with self._cv:
            self._left.add(name)
            self._arrived.discard(name)
            self._cv.notify_all()

    def wait(self, name: str) -> None:
        with self._cv:
            if self._roster is not None and name not in self._roster:
                raise RendezvousLate(name)
            if name in self._left:
                raise RendezvousLate(name)
            self._arrived.add(name)
            if self._first_t is None:
                self._first_t = time.monotonic()
            gen = self._gen
            while True:
                if self._gen != gen:                               # 이 회차가 끝났다
                    err = self._errors.get(gen)
                    if err is not None:
                        raise err
                    return
                if not self._running and self._arrived:
                    timed_out = time.monotonic() >= self._first_t + self._timeout_s
                    if len(self._arrived) >= self._need() or timed_out:
                        if self._roster is not None:
                            missing = sorted(self._roster - self._left - self._arrived)
                        else:
                            missing = ["?"] * max(0, self._need() - len(self._arrived))
                        self._roster = set(self._arrived)          # 지금 있는 기기들로 진행한다
                        self._running = True
                        break
                left_s = self._first_t + self._timeout_s - time.monotonic()
                self._cv.wait(timeout=1.0 if self._running else max(0.05, min(1.0, left_s)))
        # 여기서부터는 이 스레드가 action 을 실행한다(잠금 밖: 전원 유지 시간만큼 오래 걸릴 수 있다)
        err: BaseException | None = None
        if missing and self._on_drop is not None:
            try:
                self._on_drop(missing)
            except Exception:                                      # noqa: BLE001
                pass
        try:
            self._action()
        except BaseException as e:                                 # noqa: BLE001
            err = e
        with self._cv:
            self._errors = {gen: err}
            self._gen += 1
            self._arrived = set()
            self._first_t = None
            self._running = False
            self._cv.notify_all()
        if err is not None:
            raise err


class GroupSync:
    def __init__(self, relay, channel: int, name: str = "", barrier_timeout_s: float = 180.0,
                 vcc_channel: int | None = None, pc_pre_s: float = 30.0, settle_s: float = 2.0):
        self.relay = relay
        self.channel = int(channel)                          # ACC
        self.vcc_channel = int(vcc_channel) if vcc_channel else None
        self.name = name or f"ch{channel}"
        self.barrier_timeout_s = barrier_timeout_s
        self.pc_pre_s = pc_pre_s                             # POWER_CYCLE: ACC OFF 후 VCC 끊기 전 대기
        self.settle_s = settle_s                             # VCC ON 후 ACC ON 전 대기
        self._lock = threading.Lock()
        self._is_off = False
        self._vcc_off = False
        self._parties = 0
        self._b_off = self._b_hold = self._b_pc = None
        self._off_s = 0.0
        self._pc_off_s = 0.0
        self._vb_off_s = 0.0
        self._b_vb = None
        self.events: list[str] = []          # 전원 조작 이력(검증/디버깅용)

    # ---- TC 단위 준비 --------------------------------------------------------
    def begin_tc(self, parties) -> None:
        """이 TC 에 참여하는 DUT 수(또는 이름 목록)로 모임 지점을 새로 만든다. 이미 탈락한 DUT 는 세지 않는다."""
        if not isinstance(parties, int):
            parties = len(list(parties))
        self._parties = parties
        if parties <= 0:
            self._b_off = self._b_hold = self._b_pc = self._b_vb = None
            return
        # barrier_timeout_s 는 '모이는 시간'만 잰다. action(콜드부트, 차단 유지)이 도는 시간은 들어가지 않는다.
        t = self.barrier_timeout_s

        def drop(what):
            return lambda names: self.events.append(
                f"DROP {','.join(names)} ({what}, {t:.0f}s 안에 안 옴) @{time.monotonic():.2f}")
        self._b_pc = Rendezvous(parties, self._cold_cycle_action, t, drop("콜드부트 전"))
        self._b_vb = Rendezvous(parties, self._vcc_blink_action, t, drop("VCC 차단 전"))
        self._b_off = Rendezvous(parties, self._power_off, t, drop("차단 전"))
        # 전원을 복구하기 전에 off_s 를 둔다(action 안에서 기다린다).
        self._b_hold = Rendezvous(parties, self._power_on_after_hold, t, drop("복구 전"))

    def leave(self, name: str) -> None:
        """이 기기는 이번 TC 를 끝냈다. 남은 기기들이 이 기기를 기다리지 않게 모든 모임 지점에서 뺀다.
        run_group 이 기기 스레드가 끝날 때(통과·실패·INFRA 무엇이든) 부른다."""
        for b in (self._b_off, self._b_hold, self._b_pc, self._b_vb):
            if b is not None:
                b.leave(name)

    # ---- 전원 ----------------------------------------------------------------
    def _power_off(self) -> None:
        with self._lock:
            # 끊기 '전에' 표시한다. 차단 명령은 나갔는데 확인(verify)에서 예외가 나면 실제로는
            # 꺼졌을 수 있다. 그때 ensure_on 이 복구를 시도해야 하므로 보수적으로 꺼진 것으로 본다.
            self._is_off = True
            self.events.append(f"OFF ch{self.channel} @{time.monotonic():.2f}")
            self.relay.set(self.channel, False)

    def _power_on_after_hold(self) -> None:
        time.sleep(self._off_s)
        self._power_on()

    def _power_on(self) -> None:
        with self._lock:
            if not self._is_off:
                return
            self.relay.set(self.channel, True)
            self._is_off = False
            self.events.append(f"ON  ch{self.channel} @{time.monotonic():.2f}")

    def _vcc_set(self, on: bool) -> None:
        with self._lock:
            if on:
                if not self._vcc_off:
                    return
                self.relay.set(self.vcc_channel, True)
                self._vcc_off = False
                self.events.append(f"VCC ON  ch{self.vcc_channel} @{time.monotonic():.2f}")
            else:
                self._vcc_off = True                  # ACC 와 같은 이유로 끊기 전에 표시
                self.events.append(f"VCC OFF ch{self.vcc_channel} @{time.monotonic():.2f}")
                self.relay.set(self.vcc_channel, False)

    def ensure_on(self) -> None:
        """전원이 꺼진 채 남지 않게 한다. 멱등. ACC 를 먼저, VCC 를 나중에 올린다(VCC 마지막)."""
        err = None
        try:
            self._power_on()
        except Exception as e:                                   # noqa: BLE001
            err = e
        if self._vcc_off:
            try:
                time.sleep(self.settle_s)
                self._vcc_set(True)
            except Exception as e:                               # noqa: BLE001
                err = err or e
        if err is not None:
            raise InfraError(f"[{self.name}] 전원 복구 실패! ACC CH{self.channel} / VCC CH{self.vcc_channel} "
                             f"을 수동으로 확인하세요: {err}") from err

    # ---- 콜드부트 (ACC OFF -> VCC OFF -> ACC ON -> VCC ON, VCC 마지막) ----------
    def cold_cycle(self, off_s: float, pre_s: float | None = None) -> None:
        """그룹 전원을 한 번 완전히 끊었다 넣는다. 호출은 한 스레드에서만(barrier action 또는 recover)."""
        if self.vcc_channel is None:
            raise InfraError(f"[{self.name}] vcc_channel 이 설정되지 않아 콜드부트를 할 수 없습니다")
        pre = self.pc_pre_s if pre_s is None else pre_s
        try:
            self._power_off()                          # ACC OFF (설정에 따라 정상 종료 또는 Guard)
            time.sleep(pre)
            self._vcc_set(False)                       # VCC OFF
            time.sleep(off_s)
            self._power_on()                           # ACC ON (VCC 가 없어서 아직 안 켜짐)
            time.sleep(self.settle_s)
            self._vcc_set(True)                        # VCC ON -> 부팅 (VCC 를 맨 마지막에)
        except Exception:
            self.ensure_on()
            raise

    def _cold_cycle_action(self) -> None:
        self.cold_cycle(self._pc_off_s)

    def power_cycle(self, dut, off_s: float) -> None:
        """시트 ACTION POWER_CYCLE. 각 DUT 스레드가 호출한다. 전원은 그룹당 한 번만 조작."""
        if self._b_pc is None:
            raise InfraError(f"[{self.name}] begin_tc() 가 호출되지 않았습니다")
        if self.vcc_channel is None:
            raise InfraError(f"[{self.name}] vcc_channel 이 없어 POWER_CYCLE 을 할 수 없습니다")
        self._pc_off_s = off_s
        try:
            self._wait(self._b_pc, dut, "콜드부트 전 대기")
        except Exception:
            self.ensure_on()
            raise
        dut.wait_boot()

    # ---- B+ 소실 (ACC 는 켠 채 VCC 만 끊었다 다시 넣는다) -------------------------
    # 2026-11-24 실측(CH4): ACC 켠 채 VCC 를 끊으면 기기가 B+ 소실을 감지해 약 4초 만에 정상 종료하고,
    # VCC 가 돌아오면 ACC 가 켜져 있으므로 자동 부팅한다.
    def _vcc_blink_action(self) -> None:
        try:
            self._vcc_set(False)
            time.sleep(self._vb_off_s)
            self._vcc_set(True)
        except Exception:
            self.ensure_on()
            raise

    def vcc_blink(self, dut, off_s: float) -> None:
        """시트 ACTION VCC_BLINK:<초>. 각 DUT 스레드가 호출. 전원은 그룹당 한 번만, 그 뒤 각자 BOOT 대기."""
        if self._b_vb is None:
            raise InfraError(f"[{self.name}] begin_tc() 가 호출되지 않았습니다")
        if self.vcc_channel is None:
            raise InfraError(f"[{self.name}] vcc_channel 이 없어 VCC_BLINK 를 할 수 없습니다")
        self._vb_off_s = off_s
        try:
            self._wait(self._b_vb, dut, "VCC 차단 전 대기")
        except Exception:
            self.ensure_on()
            raise
        dut.wait_boot()

    def recover(self, off_s: float = 10.0, pre_s: float = 20.0) -> str:
        """TC 사이에서 adb 가 안 돌아온 그룹을 콜드부트로 살린다(run_group 이 단독 호출)."""
        self.cold_cycle(off_s, pre_s=pre_s)
        return f"RECOVER {self.name} acc=ch{self.channel} vcc=ch{self.vcc_channel} off={off_s:.0f}s (VCC last)"

    @property
    def is_off(self) -> bool:
        return self._is_off

    # ---- ACC 자극 (각 DUT 스레드가 호출) -----------------------------------------
    def acc_blink(self, dut, off_s: float) -> None:
        self._acc_off_hold_on(dut, off_s)
        # 4) 복구 후 각자 ACC Detect 확인
        dut.wait_log(dut.cfg.acc_detect_pattern, dut.cfg.acc_timeout_s)

    def acc_shutdown(self, dut, off_s: float) -> None:
        """시트 ACTION ACC_SHUTDOWN:<초>. ACC 를 끊으면 종료하는 설정(GUARD_MODE_TIMEOUT 이 off_s 보다 짧음)에서
        쓴다. ACC OFF -> off_s 동안 종료 -> ACC ON -> 각자 BOOT 대기. VCC 는 건드리지 않는다.
        2026-11-25 실측(0011280): GUARD_MODE_TIMEOUT=0 이면 ACC OFF 5~7초에 정상 종료, 120 이면 121초에
        Guard 만료 후 종료. ACC 를 다시 넣으면 자동 부팅한다."""
        self._acc_off_hold_on(dut, off_s)
        dut.wait_boot()

    def _acc_off_hold_on(self, dut, off_s: float) -> None:
        if self._b_off is None:
            raise InfraError(f"[{self.name}] begin_tc() 가 호출되지 않았습니다")
        self._off_s = off_s
        cfg = dut.cfg
        try:
            # 1) 모두 모이면 한 번만 끊는다
            self._wait(self._b_off, dut, "차단 전 대기")
            # 2) 각자 자기 로그에서 ACC Remove 확인. 못 봐도 일단 barrier 에는 간다
            #    (한 대가 못 봤다고 전원을 끊은 채 멈추면 안 된다).
            seen = True
            try:
                dut.wait_log(cfg.acc_remove_pattern, cfg.acc_timeout_s)
            except Exception:                                    # noqa: BLE001
                seen = False
            # 3) 모두 확인을 마치면 off_s 후 한 번만 복구한다
            self._wait(self._b_hold, dut, "복구 대기")
            if not seen:
                raise InfraError(f"[{cfg.name}] ACC 를 끊었으나 '{cfg.acc_remove_pattern}' 를 "
                                 f"{cfg.acc_timeout_s:.0f}s 내 못 봤습니다 (CH{self.channel}). "
                                 "배선/채널을 확인하세요.")
        except Exception:
            # 어떤 실패든 끊은 전원은 올려 둔다.
            self.ensure_on()
            raise

    def _wait(self, barrier: Rendezvous, dut, what: str) -> None:
        try:
            barrier.wait(dut.cfg.name)
        except RendezvousLate as e:
            raise InfraError(f"[{dut.cfg.name}] 그룹 {self.name}: {what} - 이 기기가 "
                             f"{self.barrier_timeout_s:.0f}s 안에 오지 않아 그룹이 이 기기 없이 전원을 조작했습니다") from e
        except InfraError:
            raise
        except Exception as e:                                       # noqa: BLE001
            raise InfraError(f"[{dut.cfg.name}] 그룹 {self.name}: {what} 중 전원 조작에 실패했습니다: {e}") from e
