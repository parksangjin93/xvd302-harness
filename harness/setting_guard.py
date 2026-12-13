"""
설정 변경 TC 의 원복 보장.

TAG 에 `setting_change` 가 있는 TC 는 시작 전에 setting.ini 를 통째로 백업하고,
TC 가 끝나면(통과/실패/예외 무관) 백업을 되돌린 뒤 재부팅하고 같은지 확인한다.
시트에 원복 행을 두지 않는 이유: run_tc 는 순서 있는 스텝이 하나라도 실패하면
이후 스텝을 돌리지 않으므로, 끝에 둔 원복 행은 실패했을 때 실행되지 않는다.
pytest fixture 의 teardown 은 실패해도 항상 돈다.

백업은 영속 경로(설정과 같은 디렉터리)에 둔다. /tmp 는 재부팅하면 사라질 수 있다.
하네스가 도중에 죽어 백업 파일이 남아 있으면, 다음 TC 시작 때 현재 파일과 비교한다.
같으면 백업만 지우고, 다르면 현재 파일을 .before_restore_<시각> 으로 보관하고 달랐던 키를
이벤트(setting_stale_backup)에 적은 뒤 복원한다. 스냅샷 전에는 SD 마운트를 기다린다.

SD 사본(/mnt/mmc0/config/setting.ini)이 있으면 부팅 때 NAND 를 덮어쓴다(2026-10-29 FLIC OFF 때 확인,
2026-11-23 전체 실행에서 XVD-007/011/014 가 5대 모두 이 때문에 실패). 그래서 스냅샷 시점에 SD 사본이
있으면 같이 백업·원복하고, 가드가 켜져 있는 동안 TC 의 `SHELL:` 액션이 NAND 경로를 건드리면
같은 명령을 SD 경로로 한 번 더 실행한다(시트는 NAND 경로만 쓰면 된다).
"""

from __future__ import annotations

import re
import time
from contextlib import contextmanager

import pytest

from .dut import InfraError

TAG = "setting_change"
SETTING_PATH = "/mnt/user0/config/setting.ini"
SD_SETTING_PATH = "/mnt/mmc0/config/setting.ini"
BAK_SUFFIX = ".harness_bak"
SD_MOUNT = "/mnt/mmc0"
SD_MOUNT_WAIT_S = 60.0
SD_MOUNT_POLL_S = 3.0
SD_SETTLE_UPTIME_S = 45.0
RESTORE_VERIFY_TRIES = 3
RESTORE_RETRY_WAIT_S = 30.0
# 기기는 부팅 직후 말고도 SD 를 2초쯤 내렸다 올린다(Guard 에서 Active 로 돌아오고 5초쯤 뒤의 IntRecovery).
# 그 틈에는 SD 파일이 안 보인다. 2026-11-25 야간에 XVD-007 13건이 이 때문에 실패했다(XVD-003 의 ACC 복귀 직후).
# 그래서 'SD 사본 없음'은 여러 번 봐서 정하고, SD 쪽 복사/변경이 실패하면 잠깐 뒤 한 번 다시 한다.
SD_ABSENT_CHECKS = 3
SD_ABSENT_POLL_S = 3.0
SD_RETRY_WAIT_S = 5.0
MAX_DIFF_KEYS = 20


def _sleep(s: float) -> None:          # 단위 시험에서 바꿔 끼운다
    time.sleep(s)


def _now_tag() -> str:
    return time.strftime("%Y%m%d%H%M%S")

# 랙에서 소리를 내는 TC 는 볼륨 1(LOW) 까지만 쓴다(2026-11-23 사용자 결정). 원복(보통 0)은 백업 복원이 한다.
MAX_SPEAKER_VOLUME = 1
_VOLUME_RX = re.compile(r"SPEAKER_VOLUME=(\d+)")


class SettingGuard:
    def __init__(self, dut, path: str = SETTING_PATH, emit=None, sd_path: str = SD_SETTING_PATH):
        self.dut = dut
        self.path = path
        self.bak = path + BAK_SUFFIX
        self.sd_path = sd_path
        self.files = [path]                      # 스냅샷 때 SD 사본이 있으면 추가된다
        self._emit = emit or (lambda *a, **k: None)
        self._mirroring = False

    def _sh(self, cmd: str) -> tuple[int, str]:
        return self.dut.shell(cmd, check=False)

    def _exists(self, p: str) -> bool:
        return self._sh(f"test -f {p}")[0] == 0

    def backup_exists(self) -> bool:
        return self._exists(self.bak)

    def _sd_copy_exists(self) -> bool:
        """SD 사본이 있는지. 한 번 안 보인다고 '없음'으로 치지 않고 SD_ABSENT_CHECKS 번 연속 없을 때만 없다고 본다."""
        for i in range(SD_ABSENT_CHECKS):
            if self._exists(self.sd_path):
                if i:
                    self._emit("setting_sd_retry", where="exists", tries=i + 1)
                return True
            if i < SD_ABSENT_CHECKS - 1:
                _sleep(SD_ABSENT_POLL_S)
        return False

    def _sh_sd_retry(self, cmd: str, where: str) -> tuple[int, str]:
        """SD 경로를 건드리는 명령. 실패하면 재마운트 틈일 수 있으니 SD_RETRY_WAIT_S 뒤 한 번 다시 한다."""
        rc, out = self._sh(cmd)
        if rc != 0:
            _sleep(SD_RETRY_WAIT_S)
            rc, out = self._sh(cmd)
            self._emit("setting_sd_retry", where=where, rc=rc)
        return rc, out

    def _sd_settled(self) -> bool:
        """부팅 후 SD_SETTLE_UPTIME_S 가 지났는지. 셸 reboot 뒤 부팅은 SD 가 1~2초에 마운트됐다가
        앱 기동 9~12초쯤(커널 uptime 으로는 26~30초, 앱이 uptime 17초쯤 뜬다) IntRecovery 가 2초가량 내렸다 다시 올린다(2026-11-25 실측). 처음 넣은 25초는 그 틈 바로 앞이라 0011868 XVD-002 에서 SD 사본을 놓쳤다. 그 틈에
        파일을 보면 'SD 사본 없음'이 되므로 마운트만 보고 넘어가지 않는다. uptime 을 못 읽으면 통과시킨다."""
        rc, out = self._sh("cat /proc/uptime")
        try:
            return rc != 0 or float(out.split()[0]) >= SD_SETTLE_UPTIME_S
        except (ValueError, IndexError):
            return True

    def _wait_sd_mount(self) -> bool:
        """SD 마운트를 기다린다. 부팅 후 15초쯤 지나야 마운트되므로(2026-11-25 XVD-007/014 실패 원인),
        직전 TC 가 재부팅으로 끝났으면 마운트 전에 'SD 사본 없음'으로 잘못 판정한다."""
        waited = 0.0
        while True:
            if self._sh(f"grep -q ' {SD_MOUNT} ' /proc/mounts")[0] == 0 and self._sd_settled():
                return True
            if waited >= SD_MOUNT_WAIT_S:
                self._emit("setting_sd_not_mounted", waited_s=waited)
                return False
            _sleep(SD_MOUNT_POLL_S)
            waited += SD_MOUNT_POLL_S

    def _diff_keys(self, cur: str, bak: str) -> dict:
        """현재 파일과 백업에서 값이 다른 키 → [현재, 백업]. 없는 키는 None."""
        def parse(path: str) -> dict:
            rc, out = self._sh(f"cat {path}")
            kv = {}
            for ln in (out if rc == 0 else "").replace("\r", "").splitlines():
                k, sep, v = ln.partition("=")
                if sep and k.strip() and not k.lstrip().startswith(("#", ";", "[")):
                    kv[k.strip()] = v.strip()
            return kv
        a, b = parse(cur), parse(bak)
        keys = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
        return {k: [a.get(k), b.get(k)] for k in keys[:MAX_DIFF_KEYS]}

    def _handle_stale(self) -> None:
        """이전 실행이 남긴 백업 처리 (2026-11-25 사용자 결정 A안).
        현재 파일과 같으면 백업만 지운다. 다르면 현재 파일을 .before_restore_<시각> 으로 남기고,
        달랐던 키를 이벤트에 적은 뒤 백업으로 복원한다(하네스가 TC 도중 죽었으면 현재 값은 TC 가 바꾼 값이다)."""
        stale = [p for p in (self.path, self.sd_path) if self._exists(p + BAK_SUFFIX)]
        differ = []
        for p in stale:
            if self._sh(f"cmp {p} {p}{BAK_SUFFIX}")[0] == 0:
                self._sh(f"rm -f {p}{BAK_SUFFIX}")
                self._emit("setting_stale_backup_same", path=p + BAK_SUFFIX)
                continue
            diff = self._diff_keys(p, p + BAK_SUFFIX)
            kept = ""
            if self._exists(p):
                kept = f"{p}.before_restore_{_now_tag()}"
                if self._sh(f"cp -p {p} {kept} && sync")[0] != 0:
                    raise InfraError(f"오래된 백업을 복원하기 전에 현재 파일 보관에 실패했다 ({p}). 복원하지 않았다.")
            self._emit("setting_stale_backup", path=p + BAK_SUFFIX, files=[p], kept=kept, diff=diff)
            differ.append(p)
        if differ:
            self.files = differ
            self.restore()

    def snapshot(self) -> None:
        self._wait_sd_mount()
        self._handle_stale()
        self.files = [self.path] + ([self.sd_path] if self._sd_copy_exists() else [])
        made = []
        try:
            for p in self.files:
                made.append(p)
                cp = f"cp -p {p} {p}{BAK_SUFFIX} && sync"
                rc, out = self._sh_sd_retry(cp, "backup") if p == self.sd_path else self._sh(cp)
                if rc != 0:
                    raise InfraError(f"setting.ini 백업 실패 ({p}) rc={rc}: {out[:200]}")
                if self._sh(f"cmp {p} {p}{BAK_SUFFIX}")[0] != 0:
                    # 2026-11-27: SD 쪽은 복사 직후 재마운트 틈에 걸리면 cmp 가 실패한다(XVD-007 #5,
                    # Guard -> Active 복귀 1초 뒤). 잠깐 기다렸다 복사부터 한 번 다시 한다.
                    ok = False
                    if p == self.sd_path:
                        _sleep(SD_RETRY_WAIT_S)
                        self._wait_sd_mount()
                        rc, out = self._sh(cp)
                        ok = rc == 0 and self._sh(f"cmp {p} {p}{BAK_SUFFIX}")[0] == 0
                        self._emit("setting_sd_retry", where="backup_verify", rc=0 if ok else 1)
                    if not ok:
                        raise InfraError(f"setting.ini 백업 검증 실패 ({p}, cmp 불일치)")
        except InfraError:
            # 설정은 아직 아무것도 안 바꿨다. 반쪽 백업을 남기면 다음 TC 가 '오래된 백업'으로 오인한다.
            for p in made:
                self._sh(f"rm -f {p}{BAK_SUFFIX}")
            raise
        self._start_mirror()
        self._emit("setting_snapshot", path=self.path, files=self.files)

    def _restore_mismatch(self) -> str | None:
        """복원한 파일이 백업과 같은지 본다. 다른(또는 못 읽은) 첫 경로, 모두 같으면 None."""
        if self.sd_path in self.files:
            self._wait_sd_mount()                # SD 재마운트 틈에 cmp 하면 '다르다'로 잘못 판정한다
        for p in self.files:
            if self._sh(f"cmp {p} {p}{BAK_SUFFIX}")[0] != 0:
                return p
        return None

    def restore(self) -> None:
        self._stop_mirror()
        for p in self.files:
            # TC 가 지웠을 수 있으므로(XVD-014) 백업에서 그대로 덮어쓴다
            cp = f"cp -p {p}{BAK_SUFFIX} {p} && sync"
            rc, out = self._sh_sd_retry(cp, "restore") if p == self.sd_path else self._sh(cp)
            if rc != 0:
                raise InfraError(f"setting.ini 복원 실패 ({p}) rc={rc}: {out[:200]} "
                                 f"(백업 {p}{BAK_SUFFIX} 가 남아 있다. 수동 복원 필요)")
        self.dut.reboot()
        # 복원 재부팅 직후 기기가 'System turned on by WAKEUP INTERVAL' -> SHUTDOWN(WAKEUP) 으로 한 번 더
        # 재부팅하는 일이 있다(2026-11-25 0013567 XVD-014, 약 1분). 그사이 비교하면 셸이 안 돼서 '다르다'가
        # 되고 그 기기는 뒤 TC 를 전부 잃는다. 그래서 바로 실패시키지 않고 기다렸다 다시 비교한다.
        bad = None
        for attempt in range(1, RESTORE_VERIFY_TRIES + 1):
            bad = self._restore_mismatch()
            if bad is None:
                break
            if attempt < RESTORE_VERIFY_TRIES:
                self._emit("setting_restore_retry", path=bad, attempt=attempt)
                _sleep(RESTORE_RETRY_WAIT_S)
        if bad is not None:
            rc, out = self._sh("echo ADB_OK")
            if rc != 0 or "ADB_OK" not in out:
                # 2026-12-10: ch2(1.0.3.RC1X) 에서 이 실패가 대부분 adb 가 끊겨 cmp 를 못 돌린 경우였다.
                # 파일이 정말 다른 것과 구분해서 적는다. 남은 백업은 다음 스냅샷 때 자동으로 복원된다.
                raise InfraError(f"복원 후 재부팅했는데 adb 가 돌아오지 않아 {bad} 를 백업과 비교하지 못했다 "
                                 f"({out.strip()[:80]}). 백업 {bad}{BAK_SUFFIX} 를 남겨 둔다(다음 스냅샷 때 복원).")
            raise InfraError(f"복원 후 재부팅했는데 {bad} 가 백업과 다르다 "
                             f"(앱이 기동 중 파일을 다시 쓸 수 있다). 백업 {bad}{BAK_SUFFIX} 를 남겨 둔다.")
        for p in self.files:
            self._sh(f"rm -f {p}{BAK_SUFFIX}")
        self._emit("setting_restored", path=self.path, files=self.files)

    # ---- TC 의 NAND 변경을 SD 사본에도 반영 ----

    def _start_mirror(self) -> None:
        if not hasattr(self.dut, "do_action"):
            return
        orig = self.dut.do_action
        mirror_sd = self.sd_path in self.files

        def do_action(action: str) -> None:
            name, _, arg = action.partition(":")
            is_shell = name.strip().upper() == "SHELL"
            if is_shell:
                loud = [int(v) for v in _VOLUME_RX.findall(arg) if int(v) > MAX_SPEAKER_VOLUME]
                if loud:
                    raise InfraError(f"SPEAKER_VOLUME={loud[0]} 은 랙 상한({MAX_SPEAKER_VOLUME})을 넘는다. "
                                     f"TC 를 실행하지 않았다: {arg[:120]}")
            if is_shell and mirror_sd and self.path in arg:
                cmd = arg.replace(self.path, self.sd_path)
                rc, out = self._sh_sd_retry(cmd, "mirror")
                self._emit("setting_mirror_sd", cmd=cmd, rc=rc)
                if rc != 0:
                    raise InfraError(f"SD 사본에 같은 변경을 못 했다 rc={rc}: {cmd} / {out[:200]}")
            return orig(action)

        self.dut.do_action = do_action           # 인스턴스 속성으로 덮어쓴다. _stop_mirror 가 지운다
        self._mirroring = True

    def _stop_mirror(self) -> None:
        if self._mirroring:
            try:
                del self.dut.do_action
            except AttributeError:
                pass
            self._mirroring = False

    @contextmanager
    def protect(self):
        self.snapshot()
        try:
            yield self
        finally:
            self.restore()


@pytest.fixture
def setting_guard(request):
    """
    check_forbidden 이 이 fixture 를 요청한다. 의존 대상이라 check_forbidden 의 teardown
    (금지 패턴 검사) 이 먼저 끝난 뒤에 복원 재부팅이 돈다. 그 순서가 아니면 복원 재부팅의
    SW FAULT 줄이 이 TC 의 금지 패턴으로 잡힌다.
    """
    dut = request.getfixturevalue("dut")
    case = request.node.callspec.params.get("case") if hasattr(request.node, "callspec") else None
    tags = getattr(case, "tags", [])
    # offline 재생 dut 에는 shell 이 없다. 설정을 바꿀 수 없으므로 가드도 필요 없다.
    if TAG not in tags or not hasattr(dut, "shell"):
        yield None
        return
    ev = getattr(request.config, "_ev", None)
    emit = (lambda name, **kw: ev.emit(name, tc_id=getattr(case, "tc_id", ""), **kw)) if ev else None
    guard = SettingGuard(dut, emit=emit)
    try:
        with guard.protect():
            yield guard
    except InfraError:
        # 복원이 안 됐을 수 있다. 바뀐 설정으로 뒤 TC 가 도는 걸 막는다.
        request.session._infra_streak = 99          # noqa: SLF001
        raise
