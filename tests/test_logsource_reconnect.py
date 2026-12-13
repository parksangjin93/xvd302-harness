"""
AdbLogSource 재연결 스크립트 단위 시험 (adb 없음).

시작 위치 판단은 기기 안의 셸 스크립트가 한다(REMOTE_TAIL). 여기서는 스크립트가 올바른 값으로
만들어지는지만 본다. 스크립트 동작 자체는 2026-11-25 0011389 에서 세 경우(처음 연결 / 같은 파일 /
다른 파일)를 실기로 확인했다.

실행: python -m pytest tests/test_logsource_reconnect.py --noconftest -v
"""

from __future__ import annotations

import harness.logsource as ls
from harness.logsource import AdbLogSource, remote_tail_cmd

OLD = "/mnt/user0/syslog_2026_11_25_07_26_30"


def test_처음_연결이면_이전_파일_없이_만든다():
    cmd = remote_tail_cmd("")
    assert "last=''; n=0;" in cmd
    assert "{LAST}" not in cmd


def test_재연결이면_이전_파일_이름을_넘긴다():
    assert f"last='{OLD}'; n=0;" in remote_tail_cmd(OLD)


def test_파일이_바뀌었거나_없으면_처음부터_읽는_분기가_있다():
    cmd = remote_tail_cmd(OLD)
    assert 'if [ -n "$last" ] && [ "$f" != "$last" ]; then n=+1; fi;' in cmd     # 재부팅으로 파일이 바뀜
    assert 'if [ -z "$f" ]; then if [ -n "$last" ]; then n=+1; fi;' in cmd        # 정상 종료 뒤 아직 파일 없음
    assert "last=$f;" in cmd                                                       # 한 번 넘어간 뒤에도 기준을 갱신


def test_셸에_넣기_위험한_이름은_처음_연결로_취급한다():
    assert "last='';" in remote_tail_cmd("/mnt/user0/x'; reboot; '")
    assert "reboot" not in remote_tail_cmd("/mnt/user0/x'; reboot; '")


def test_run_은_처음엔_빈_이름_재연결엔_읽던_파일을_넘긴다(monkeypatch):
    src = AdbLogSource("x", fota=False)
    src.RECONNECT_WAIT_S = 0
    cmds = []

    class Proc:
        def __init__(self, lines):
            self.stdout = iter(lines)

        def wait(self):
            return 0

        def poll(self):
            return 0

    def popen(args, **kw):
        cmds.append(args[-1])
        if len(cmds) == 1:
            return Proc([f"@@FILE {OLD}\n".encode(), b"Nov 25 07:26:31 xvd302 user.notice dr: hello\n"])
        src._stop.set()                                  # 두 번째 연결에서 끝낸다
        return Proc([])
    monkeypatch.setattr(ls, "adb_serials", lambda: ["x"])
    monkeypatch.setattr(ls.subprocess, "Popen", popen)
    src._run()
    assert "last='';" in cmds[0]
    assert f"last='{OLD}';" in cmds[1]
    assert src.next_line(0.1).text == "dr: hello"
