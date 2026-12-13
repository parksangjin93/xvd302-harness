"""
setting_guard 단위 시험 (가짜 DUT, 실장비 없음).

실행: python -m pytest tests/test_setting_guard.py --noconftest -p pytester -v
"""

from __future__ import annotations

import textwrap

import pytest

from harness.dut import InfraError
from harness.setting_guard import SettingGuard, SETTING_PATH, SD_SETTING_PATH

BAK = SETTING_PATH + ".harness_bak"
SD_BAK = SD_SETTING_PATH + ".harness_bak"


class FakeDut:
    """파일시스템을 dict 로 흉내 낸다. 지원 명령: cp -p / cmp / test -f / rm -f / sync."""

    def __init__(self, files=None, rewrite_on_boot=None, fail_cp=False, mount_after=0, sd_late=None):
        self.fs = dict(files or {SETTING_PATH: "A=1\nB=2\n"})
        self.reboots = 0
        self.cmds: list[str] = []
        self.rewrite_on_boot = rewrite_on_boot      # 부팅 시 앱이 파일을 다시 쓰는 경우
        self.fail_cp = fail_cp                      # True: 모든 cp 실패 / 문자열: 그 경로를 읽는 cp 만 실패
        self.mount_after = mount_after              # 마운트 확인을 이 횟수만큼 실패시킨 뒤 성공 (None: 끝까지 실패)
        self.sd_late = sd_late                      # 마운트되는 순간 나타나는 SD 파일들
        self.mount_checks = 0
        self._out = ""

    def shell(self, cmd, timeout=30, check=True):
        self.cmds.append(cmd)
        self._out = ""
        for part in [p.strip() for p in cmd.split("&&")]:
            rc = self._one(part)
            if rc != 0:
                return rc, ""
        return 0, self._out

    def _one(self, c: str) -> int:
        a = c.split()
        if a[0] == "sync":
            return 0
        if a[0] == "echo":
            if getattr(self, "adb_lost", False):
                self._out = "error: device not found"
                return -1
            self._out = " ".join(a[1:]) + "\n"
            return 0
        if a[0] == "grep" and "/proc/mounts" in c:
            self.mount_checks += 1
            if self.mount_after is None or self.mount_checks <= self.mount_after:
                return 1
            if self.sd_late:
                self.fs.update(self.sd_late)
                self.sd_late = None
            return 0
        if a[0] == "cat":
            if a[1] not in self.fs:
                return 1
            self._out = self.fs[a[1]]
            return 0
        if a[:2] == ["cp", "-p"]:
            if self.fail_cp is True or self.fail_cp == a[2] or a[2] not in self.fs:
                return 1
            self.fs[a[3]] = self.fs[a[2]]
            return 0
        if a[0] == "cmp":
            return 0 if self.fs.get(a[1]) == self.fs.get(a[2]) and a[1] in self.fs else 1
        if a[:2] == ["test", "-f"]:
            return 0 if a[2] in self.fs else 1
        if a[:2] == ["rm", "-f"]:
            self.fs.pop(a[2], None)
            return 0
        raise AssertionError(f"가짜 DUT 가 모르는 명령: {c}")

    def reboot(self):
        self.reboots += 1
        if self.rewrite_on_boot is not None:
            self.fs[SETTING_PATH] = self.rewrite_on_boot

    def do_action(self, action):
        name, _, arg = action.partition(":")
        if name == "SHELL":
            self.shell(arg)
        elif name == "REBOOT":
            self.reboot()


def change(d: FakeDut):
    d.fs[SETTING_PATH] = "A=9\nB=2\n"


def test_정상_경로는_원복하고_백업을_지운다():
    d = FakeDut()
    with SettingGuard(d).protect():
        change(d)
    assert d.fs[SETTING_PATH] == "A=1\nB=2\n"
    assert BAK not in d.fs
    assert d.reboots == 1


def test_본문이_예외로_끝나도_원복한다():
    d = FakeDut()
    with pytest.raises(RuntimeError):
        with SettingGuard(d).protect():
            change(d)
            raise RuntimeError("스텝 실패")
    assert d.fs[SETTING_PATH] == "A=1\nB=2\n"
    assert d.reboots == 1


def test_이전_실행이_남긴_백업이_있으면_먼저_복원한다():
    d = FakeDut({SETTING_PATH: "A=9\nB=2\n", BAK: "A=1\nB=2\n"})
    g = SettingGuard(d)
    g.snapshot()
    assert d.fs[SETTING_PATH] == "A=1\nB=2\n"
    assert d.reboots == 1                      # 낡은 백업을 복원하면서 재부팅
    assert d.fs[BAK] == "A=1\nB=2\n"          # 새 스냅샷이 다시 만들어졌다


def test_복원후_파일이_다르면_InfraError_이고_백업은_남긴다():
    d = FakeDut(rewrite_on_boot="A=1\nB=2\nC=3\n")   # 앱이 부팅하며 키를 추가
    with pytest.raises(InfraError, match="백업과 다르다"):
        with SettingGuard(d).protect():
            change(d)
    assert BAK in d.fs


def test_복원후_adb_가_없으면_비교_못함으로_적는다(monkeypatch):
    import harness.setting_guard as sgm
    monkeypatch.setattr(sgm, "_sleep", lambda s: None)
    d = FakeDut(rewrite_on_boot="A=1\nB=2\nC=3\n")
    with pytest.raises(InfraError, match="adb 가 돌아오지 않아"):
        with SettingGuard(d).protect():
            change(d)
            d.adb_lost = True                     # 원복 재부팅 뒤 adb 가 끊긴 상황
    assert BAK in d.fs


def test_백업_실패면_InfraError_이고_본문은_실행되지_않는다():
    d = FakeDut(fail_cp=True)
    ran = []
    with pytest.raises(InfraError):
        with SettingGuard(d).protect():
            ran.append(1)
    assert ran == []
    assert d.reboots == 0


# ---- SD 사본(/mnt/mmc0/config/setting.ini) 이 있을 때 ----

def with_sd():
    return FakeDut({SETTING_PATH: "A=1\nB=2\n", SD_SETTING_PATH: "A=1\nB=2\n"})


def test_SD_사본이_있으면_TC_의_NAND_변경이_SD_에도_들어가고_둘_다_원복된다():
    d = with_sd()
    with SettingGuard(d).protect():
        d.do_action(f"SHELL:rm -f {SETTING_PATH}")           # XVD-014 처럼 NAND 를 지우는 TC
        assert SETTING_PATH not in d.fs
        assert SD_SETTING_PATH not in d.fs                   # SD 에도 같은 명령이 들어갔다
    assert d.fs[SETTING_PATH] == "A=1\nB=2\n"
    assert d.fs[SD_SETTING_PATH] == "A=1\nB=2\n"
    assert BAK not in d.fs and SD_BAK not in d.fs
    assert d.reboots == 1
    assert "do_action" not in vars(d)                        # 끝나면 반영 장치를 걷어낸다


def test_SD_사본이_없으면_SD_경로를_건드리지_않는다():
    d = FakeDut()
    with SettingGuard(d).protect():
        d.do_action(f"SHELL:rm -f {SETTING_PATH}")
    assert SD_SETTING_PATH not in d.fs
    assert not any(SD_SETTING_PATH + " " in c or c.endswith(SD_SETTING_PATH) for c in d.cmds
                   if not c.startswith("test -f"))
    assert d.fs[SETTING_PATH] == "A=1\nB=2\n"


def test_SD_사본이_재부팅_뒤_다르면_InfraError_이고_SD_백업은_남긴다():
    d = with_sd()
    orig = d.reboot

    def rb():
        orig()
        d.fs[SD_SETTING_PATH] = "A=1\nB=2\nC=3\n"            # 앱이 SD 사본을 다시 쓰는 경우
    d.reboot = rb
    with pytest.raises(InfraError):
        with SettingGuard(d).protect():
            pass
    assert SD_BAK in d.fs


def test_SD_백업만_남아_있어도_먼저_복원한다():
    d = FakeDut({SETTING_PATH: "A=1\nB=2\n", SD_SETTING_PATH: "A=9\n", SD_BAK: "A=1\nB=2\n"})
    SettingGuard(d).snapshot()
    assert d.fs[SD_SETTING_PATH] == "A=1\nB=2\n"
    assert d.reboots == 1


def test_NAND_를_안_건드리는_SHELL_과_REBOOT_은_SD_로_복제하지_않는다():
    d = with_sd()
    g = SettingGuard(d)
    g.snapshot()
    n = len(d.cmds)
    d.do_action("SHELL:sync")
    d.do_action("REBOOT")
    assert d.cmds[n:] == ["sync"]
    g.restore()


# ---- 2026-11-25: SD 마운트 대기 / 반쪽 백업 정리 / 오래된 백업 처리(A안) ----

@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    import harness.setting_guard as sg
    monkeypatch.setattr(sg, "_sleep", lambda s: None)


def events():
    got = []
    return got, (lambda name, **kw: got.append((name, kw)))


def test_SD_가_늦게_마운트돼도_기다렸다가_SD_사본까지_백업한다():
    d = FakeDut(mount_after=3, sd_late={SD_SETTING_PATH: "A=1\nB=2\n"})
    g = SettingGuard(d)
    g.snapshot()
    assert g.files == [SETTING_PATH, SD_SETTING_PATH]
    assert SD_BAK in d.fs
    g.restore()


def test_SD_가_끝까지_마운트_안_되면_NAND_만_다루고_이벤트를_남긴다():
    got, emit = events()
    d = FakeDut(mount_after=None)
    g = SettingGuard(d, emit=emit)
    g.snapshot()
    assert g.files == [SETTING_PATH]
    assert any(n == "setting_sd_not_mounted" for n, _ in got)
    g.restore()


def test_백업_도중_실패하면_반쪽_백업을_남기지_않는다():
    d = with_sd()
    d.fail_cp = SD_SETTING_PATH                      # NAND 백업은 되고 SD 백업에서 실패
    with pytest.raises(InfraError):
        SettingGuard(d).snapshot()
    assert BAK not in d.fs and SD_BAK not in d.fs
    assert d.fs[SETTING_PATH] == "A=1\nB=2\n"
    assert d.reboots == 0


def test_오래된_백업이_현재와_같으면_지우기만_하고_재부팅하지_않는다():
    got, emit = events()
    d = FakeDut({SETTING_PATH: "A=1\nB=2\n", BAK: "A=1\nB=2\n"})
    g = SettingGuard(d, emit=emit)
    g._handle_stale()
    assert BAK not in d.fs
    assert d.reboots == 0
    assert [n for n, _ in got] == ["setting_stale_backup_same"]


def test_오래된_백업이_다르면_현재_파일을_보관하고_다른_키를_적은_뒤_복원한다():
    got, emit = events()
    d = FakeDut({SETTING_PATH: "A=9\nB=2\nC=5\n", BAK: "A=1\nB=2\n"})
    g = SettingGuard(d, emit=emit)
    g._handle_stale()
    assert d.fs[SETTING_PATH] == "A=1\nB=2\n"
    assert d.reboots == 1
    kept = [p for p in d.fs if ".before_restore_" in p]
    assert len(kept) == 1 and d.fs[kept[0]] == "A=9\nB=2\nC=5\n"
    ev = [kw for n, kw in got if n == "setting_stale_backup"][0]
    assert ev["diff"] == {"A": ["9", "1"], "C": ["5", None]}
    assert ev["kept"] == kept[0]


def test_TC_가_파일을_지운_채_남은_백업도_복원한다():
    d = FakeDut({BAK: "A=1\nB=2\n"})               # XVD-014 도중 죽은 경우: 현재 파일 없음
    SettingGuard(d)._handle_stale()
    assert d.fs[SETTING_PATH] == "A=1\nB=2\n"
    assert not [p for p in d.fs if ".before_restore_" in p]


# ---- 랙 볼륨 상한(SPEAKER_VOLUME <= 1) ----

def test_SPEAKER_VOLUME_2_이상은_실행_전에_막고_원복한다():
    d = FakeDut({SETTING_PATH: "SPEAKER_VOLUME=0\n"})
    with pytest.raises(InfraError):
        with SettingGuard(d).protect():
            d.do_action(f"SHELL:sed -i 's/^SPEAKER_VOLUME=.*/SPEAKER_VOLUME=2/' {SETTING_PATH}")
    assert not any("SPEAKER_VOLUME=2" in c for c in d.cmds)   # 명령 자체가 기기로 안 갔다
    assert d.fs[SETTING_PATH] == "SPEAKER_VOLUME=0\n"
    assert d.reboots == 1


def test_SPEAKER_VOLUME_1_은_허용되고_끝나면_0_으로_돌아온다():
    d = FakeDut({SETTING_PATH: "SPEAKER_VOLUME=0\n"})
    with SettingGuard(d).protect():
        d.do_action("SHELL:sync")                                 # 가짜 DUT 는 sed 를 모르므로 값은 직접 바꾼다
        d.fs[SETTING_PATH] = "SPEAKER_VOLUME=1\n"
    assert d.fs[SETTING_PATH] == "SPEAKER_VOLUME=0\n"


# ---- fixture 수준: check_forbidden 보다 나중에 정리되는지, 실패 TC 에서도 도는지 ----

CONFTEST = textwrap.dedent('''
    import pytest
    from harness.setting_guard import setting_guard  # noqa: F401
    from tests.test_setting_guard import FakeDut

    ORDER = []

    class Case:
        def __init__(self, tc_id, tags): self.tc_id, self.tags = tc_id, tags

    @pytest.fixture(scope="session")
    def dut():
        d = FakeDut()
        orig = d.reboot
        def rb():
            ORDER.append("restore_reboot"); orig()
        d.reboot = rb
        return d

    def pytest_generate_tests(metafunc):
        if "case" in metafunc.fixturenames:
            metafunc.parametrize("case", [Case("T-PLAIN", []), Case("T-FAIL", ["setting_change"]),
                                          Case("T-OK", ["setting_change"])], ids=["plain", "fail", "ok"])

    @pytest.fixture(autouse=True)
    def check_forbidden(request, dut, setting_guard):
        yield
        ORDER.append("forbidden_check")
''')

TEST = textwrap.dedent('''
    import pytest
    from conftest import ORDER
    from harness.setting_guard import SETTING_PATH

    def test_case(case, dut, setting_guard):
        if case.tc_id == "T-PLAIN":
            assert setting_guard is None
            return
        assert setting_guard is not None
        dut.fs[SETTING_PATH] = "CHANGED\\n"
        if case.tc_id == "T-FAIL":
            pytest.fail("스텝 실패")

    def test_zz_final(dut):
        # 앞의 TC 들이 모두 끝난 뒤: 설정이 원래 값이고 백업이 없어야 한다
        assert dut.fs[SETTING_PATH] == "A=1\\nB=2\\n"
        assert SETTING_PATH + ".harness_bak" not in dut.fs
        assert dut.reboots == 2
        # 복원 재부팅은 항상 그 TC 의 금지 패턴 검사보다 뒤에 와야 한다
        # plain: 검사만 / fail, ok: 검사 다음에 복원 재부팅 (test_zz_final 자신의 검사는 아직 안 찍힘)
        assert ORDER == ["forbidden_check",
                         "forbidden_check", "restore_reboot",
                         "forbidden_check", "restore_reboot"], ORDER
''')


def test_fixture_가_실패한_TC_에서도_원복하고_순서를_지킨다(pytester, monkeypatch):
    from pathlib import Path
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    pytester.makeconftest(CONFTEST)
    pytester.makepyfile(test_inner=TEST)
    res = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-q")
    # 의도된 실패는 T-FAIL 하나뿐이다. 나머지(원복 확인 test_zz_final 포함)는 모두 통과해야 한다.
    res.assert_outcomes(passed=3, failed=1)


# ---- 2026-11-25: 부팅 직후 SD 재마운트 틈(IntRecovery) 피하기 ----

def test_마운트돼_있어도_부팅_직후면_기다린다(monkeypatch):
    import harness.setting_guard as sg
    d = with_sd()
    d.fs["/proc/uptime"] = "8.50 3.10\n"
    slept = []

    def fake_sleep(s):
        slept.append(s)
        d.fs["/proc/uptime"] = f"{8.5 + sum(slept):.2f} 3.10\n"
    monkeypatch.setattr(sg, "_sleep", fake_sleep)
    g = SettingGuard(d)
    assert g._wait_sd_mount() is True
    assert 8.5 + sum(slept) >= sg.SD_SETTLE_UPTIME_S
    assert sum(slept) < sg.SD_MOUNT_WAIT_S


def test_부팅한_지_오래됐으면_기다리지_않는다(monkeypatch):
    import harness.setting_guard as sg
    d = with_sd()
    d.fs["/proc/uptime"] = "6312.00 100.0\n"
    slept = []
    monkeypatch.setattr(sg, "_sleep", slept.append)
    assert SettingGuard(d)._wait_sd_mount() is True
    assert slept == []


def test_복원_재부팅_뒤에도_SD_안정을_기다린_다음_비교한다(monkeypatch):
    import harness.setting_guard as sg
    d = with_sd()
    d.fs["/proc/uptime"] = "900.0 1.0\n"
    orig = d.reboot

    def rb():
        orig()
        d.fs["/proc/uptime"] = "3.0 1.0\n"
        d.sd_gone = d.fs.pop(SD_SETTING_PATH)            # 재마운트 틈: SD 파일이 잠깐 안 보인다
    d.reboot = rb

    def fake_sleep(s):
        d.fs["/proc/uptime"] = "50.0 1.0\n"
        d.fs[SD_SETTING_PATH] = d.sd_gone
    monkeypatch.setattr(sg, "_sleep", fake_sleep)
    with SettingGuard(d).protect():
        pass
    assert BAK not in d.fs and SD_BAK not in d.fs       # 틈을 지나서 비교했으므로 정상 원복으로 끝난다


# ---- 2026-11-26: 부팅과 무관한 SD 재마운트 틈 (Guard -> Active 복귀 뒤 IntRecovery) ----

def sd_gap(d, monkeypatch, come_back_after=1):
    """SD 사본을 잠깐 안 보이게 하고, _sleep 이 come_back_after 번 불리면 다시 보이게 한다."""
    import harness.setting_guard as sg
    hidden = {"v": d.fs.pop(SD_SETTING_PATH)}
    slept = []

    def fake_sleep(s):
        slept.append(s)
        if len(slept) >= come_back_after and hidden["v"] is not None:
            d.fs[SD_SETTING_PATH] = hidden["v"]
            hidden["v"] = None
    monkeypatch.setattr(sg, "_sleep", fake_sleep)
    return slept


def test_스냅샷_순간_SD_사본이_잠깐_안_보여도_다시_봐서_같이_백업한다(monkeypatch):
    got, emit = events()
    d = with_sd()
    slept = sd_gap(d, monkeypatch)
    g = SettingGuard(d, emit=emit)
    g.snapshot()
    assert g.files == [SETTING_PATH, SD_SETTING_PATH]
    assert SD_BAK in d.fs
    assert len(slept) == 1
    assert ("setting_sd_retry", {"where": "exists", "tries": 2}) in got
    g.restore()


def test_SD_사본이_정말_없으면_정해진_횟수만_보고_NAND_만_다룬다(monkeypatch):
    import harness.setting_guard as sg
    slept = []
    monkeypatch.setattr(sg, "_sleep", slept.append)
    d = FakeDut()
    g = SettingGuard(d)
    g.snapshot()
    assert g.files == [SETTING_PATH]
    assert slept == [sg.SD_ABSENT_POLL_S] * (sg.SD_ABSENT_CHECKS - 1)
    g.restore()


def test_SD_백업_복사가_틈에_걸려_실패해도_잠깐_뒤_다시_해서_성공한다(monkeypatch):
    import harness.setting_guard as sg
    d = with_sd()
    g = SettingGuard(d)
    orig = d.shell
    state = {"fail_next_sd_cp": True}

    def shell(cmd, timeout=30, check=True):
        if state["fail_next_sd_cp"] and cmd.startswith(f"cp -p {SD_SETTING_PATH} "):
            state["fail_next_sd_cp"] = False
            return 1, "cp: cannot stat"
        return orig(cmd, timeout, check)
    d.shell = shell
    slept = []
    monkeypatch.setattr(sg, "_sleep", slept.append)
    g.snapshot()
    assert SD_BAK in d.fs
    assert slept == [sg.SD_RETRY_WAIT_S]
    g.restore()


def test_SD_백업_비교가_틈에_걸려_실패해도_복사부터_다시_해서_통과한다(monkeypatch):
    import harness.setting_guard as sg
    got, emit = events()
    d = with_sd()
    g = SettingGuard(d, emit=emit)
    orig = d.shell
    state = {"fail_next_sd_cmp": True}

    def shell(cmd, timeout=30, check=True):
        if state["fail_next_sd_cmp"] and cmd.startswith(f"cmp {SD_SETTING_PATH} "):
            state["fail_next_sd_cmp"] = False
            return 1, "cmp: EOF"
        return orig(cmd, timeout, check)
    d.shell = shell
    slept = []
    monkeypatch.setattr(sg, "_sleep", slept.append)
    g.snapshot()
    assert SD_BAK in d.fs
    assert sg.SD_RETRY_WAIT_S in slept
    assert ("setting_sd_retry", {"where": "backup_verify", "rc": 0}) in got
    g.restore()


def test_SD_백업_비교가_다시_해도_다르면_InfraError_이고_반쪽_백업을_남기지_않는다(monkeypatch):
    import harness.setting_guard as sg
    d = with_sd()
    g = SettingGuard(d)
    orig = d.shell

    def shell(cmd, timeout=30, check=True):
        if cmd.startswith(f"cmp {SD_SETTING_PATH} "):
            return 1, "differ"
        return orig(cmd, timeout, check)
    d.shell = shell
    monkeypatch.setattr(sg, "_sleep", lambda s: None)
    with pytest.raises(InfraError):
        g.snapshot()
    assert BAK not in d.fs and SD_BAK not in d.fs


def test_SD_에_같은_변경을_넣다가_틈에_걸려도_다시_해서_반영한다(monkeypatch):
    import harness.setting_guard as sg
    d = with_sd()
    g = SettingGuard(d)
    g.snapshot()
    orig = d.shell
    state = {"fail": True}

    def shell(cmd, timeout=30, check=True):
        if state["fail"] and cmd == f"rm -f {SD_SETTING_PATH}":
            state["fail"] = False
            return 1, "No such file or directory"
        return orig(cmd, timeout, check)
    d.shell = shell
    slept = []
    monkeypatch.setattr(sg, "_sleep", slept.append)
    d.do_action(f"SHELL:rm -f {SETTING_PATH}")
    assert SD_SETTING_PATH not in d.fs and SETTING_PATH not in d.fs
    assert slept == [sg.SD_RETRY_WAIT_S]
    g.restore()
    assert d.fs[SD_SETTING_PATH] == "A=1\nB=2\n"


# ---- 2026-11-25: 복원 재부팅 뒤 기기가 스스로 한 번 더 재부팅하는 경우 ----

def test_복원_비교가_잠깐_실패해도_기다렸다_다시_비교해서_통과한다(monkeypatch):
    import harness.setting_guard as sg
    got, emit = events()
    d = with_sd()
    orig_shell = d.shell
    state = {"down": False}

    def shell(cmd, timeout=30, check=True):
        if state["down"]:
            return -1, ""                                # 기기가 재부팅 중이라 셸이 안 된다
        return orig_shell(cmd, timeout, check)
    d.shell = shell
    orig_reboot = d.reboot

    def rb():
        orig_reboot()
        state["down"] = True
    d.reboot = rb

    def fake_sleep(s):
        if s == sg.RESTORE_RETRY_WAIT_S:
            state["down"] = False                        # 다시 올라왔다
    monkeypatch.setattr(sg, "_sleep", fake_sleep)
    with SettingGuard(d, emit=emit).protect():
        pass
    assert BAK not in d.fs and SD_BAK not in d.fs
    assert [kw["attempt"] for n, kw in got if n == "setting_restore_retry"] == [1]


def test_복원_비교가_끝까지_다르면_정해진_횟수만_보고_InfraError(monkeypatch):
    import harness.setting_guard as sg
    got, emit = events()
    d = FakeDut(rewrite_on_boot="A=1\nB=2\nC=3\n")
    with pytest.raises(InfraError):
        with SettingGuard(d, emit=emit).protect():
            pass
    assert len([n for n, _ in got if n == "setting_restore_retry"]) == sg.RESTORE_VERIFY_TRIES - 1
    assert BAK in d.fs
