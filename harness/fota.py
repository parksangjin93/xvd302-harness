"""
FOTA 자동 캡처 (XVD-302 / XVD-302X). fota-portal 스킬의 저장 컨벤션을 따른다.
crx-continuous/adb_console.py 의 FotaWatcher 와 같은 규칙이다 (이 프로젝트는 독립이라 복사해 둠).

  파일명  <제품>_<구버전> TO <제품>_<신버전>.txt   (미완료면 끝에 " (미완료)",
          같은 쌍이 이미 있으면 끝에 (HH-MM))
  위치    \\\\fs2\\TEAM_ds1\\FW팀\\박상진\\FOTA\\  (접근 안 되면 Desktop\\log)
  구간    마지막 트리거 줄 ~ 새 버전의 RecorderFWVersion 줄
            시작  ServerCmdQueue::new cmd(DOWNLOAD FW)   (재시도로 또 찍히면 거기서 다시 시작)
            버전  OLD:<구>, NEW:<신>
            종료  RecorderFWVersion : XVD-302_<신> ...
  버전이 X 로 끝나면 XVD-302X, 아니면 XVD-302.

adb 뷰어(adb_web_view.py)도 같은 기기를 보고 있으면 둘 다 저장하려 한다.
방금(DUP_WINDOW_S 초 안에) 같은 이름으로 저장된 파일이 있으면 건너뛴다.
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path

SAVE_DIR_NET = Path(r"\\fs2\TEAM_ds1\FW팀\박상진\FOTA")
SAVE_DIR_FALLBACK = Path(r"C:\Users\HW-RACK\Desktop\log")

TRIGGER_RE = re.compile(r"ServerCmdQueue::new cmd\(DOWNLOAD FW\)")
# 버전 문자만 허용한다 - 바이너리 쓰레기 줄에 OLD:/NEW: 가 섞여 파일명이 깨진 적이 있다.
OLDNEW_RE = re.compile(r"\bOLD:([0-9A-Za-z._-]+),\s*NEW:([0-9A-Za-z._-]+)")
DONE_RE = re.compile(r"RecorderFWVersion\s*:\s*([^\s(]+)")
# 2.0.0.T5X 부터는 FW_VERSION/RecorderFWVersion 에 버전 숫자가 안 찍힌다("XVD-302_" 뿐).
# 대신 부팅 때 "(LogWriter) F/W UPGRADE(<구>-><신>,OK)" 가 찍힌다(구 버전이 빌 때도 있다).
UPGRADE_RE = re.compile(r"F/W UPGRADE\(([0-9A-Za-z._-]*)->([0-9A-Za-z._-]+),\s*OK\)")
TIMEOUT_S = 30 * 60           # 이 시간 안에 완료 줄이 안 나오면 미완료로 저장
DUP_WINDOW_S = 300
# syslog: "Oct 16 05:45:26 qrbx210-rbx user.notice dr: 본문" -> "05:45:26 dr: 본문"
SYSLOG_RE = re.compile(r"^[A-Z][a-z]{2} +\d+ (\d\d:\d\d:\d\d) \S+ \S+\.\S+ (.*)$")


def product_of(version: str) -> str:
    return "XVD-302X" if version.endswith("X") else "XVD-302"


def default_save_dir() -> Path:
    try:
        if SAVE_DIR_NET.exists():
            return SAVE_DIR_NET
    except OSError:
        pass
    return SAVE_DIR_FALLBACK


class FotaWatcher:
    """줄을 하나씩 feed() 하면 FOTA 구간을 잘라 저장한다. 스레드 하나에서만 호출할 것."""

    def __init__(self, serial: str, say=print, save_dir: Path | None = None):
        self.serial = serial
        self.say = say
        self.save_dir = save_dir            # None 이면 저장할 때마다 default_save_dir()
        self.lines: list[str] | None = None  # None = 캡처 중 아님
        self.old = ""
        self.new = ""
        self.started = 0.0
        self.saved: list[Path] = []

    @staticmethod
    def _convert(text: str) -> str:
        now = datetime.now()
        pc = f"[{now:%m-%d %H:%M:%S}.{now.microsecond // 1000:03d}]"
        m = SYSLOG_RE.match(text)
        return f"{pc} {m.group(1)} {m.group(2)}" if m else f"{pc} {text}"

    def feed(self, text: str) -> None:
        if TRIGGER_RE.search(text):
            # 마지막 트리거 기준으로 다시 잡는다 - 재시도로 여러 번 찍힐 수 있다.
            self.lines = []
            self.old = self.new = ""
            self.started = time.monotonic()
            self.say(f"[{self.serial}] FOTA 트리거 감지 - 캡처 시작")
        if self.lines is None:
            return
        self.lines.append(self._convert(text))
        m = OLDNEW_RE.search(text)
        if m:
            self.old, self.new = m.group(1), m.group(2)
            return
        m = UPGRADE_RE.search(text)
        if m and (not self.new or m.group(2) == self.new):
            self.new = m.group(2)
            self.old = self.old or m.group(1)
            self._save(done=True)
            return
        m = DONE_RE.search(text)
        if m and self.new:
            token = m.group(1)
            ver = token.split("_", 1)[1] if token.startswith("XVD-302") and "_" in token else token
            if ver == self.new:
                self._save(done=True)
                return
        if time.monotonic() - self.started > TIMEOUT_S:
            self._save(done=False)

    def _save(self, done: bool) -> None:
        lines, self.lines = self.lines or [], None
        new = self.new or "UNKNOWN"
        old = self.old or "UNKNOWN"
        prod = product_of(new)
        base = f"{prod}_{old} TO {prod}_{new}" + ("" if done else " (미완료)")
        out_dir = self.save_dir or default_save_dir()
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / f"{base}.txt"
            if path.exists():
                if time.time() - path.stat().st_mtime < DUP_WINDOW_S:
                    self.say(f"[{self.serial}] FOTA 캡처는 이미 저장됨(다른 감시기): {path}")
                    return
                path = out_dir / f"{base} ({datetime.now():%H-%M}).txt"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.saved.append(path)
            self.say(f"[{self.serial}] FOTA 캡처 저장: {path}")
        except OSError as e:
            self.say(f"[{self.serial}] FOTA 캡처 저장 실패: {e}")
