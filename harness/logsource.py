"""
로그 소스.

LogSource 인터페이스(start/stop/next_line/now)는 CRX 하네스와 같다.
verdict.py 는 이 인터페이스만 쓴다.

  SyslogFileSource  오프라인 재생. 기기에서 받은 syslog(.gz 포함)를 읽는다.
  AdbLogSource      실시간. adb 로 기기의 syslog 를 tail -F 한다.

두 소스가 같은 정규화(normalize)를 거치므로 시트의 VALUE 는 오프라인에서 검증한
그대로 live 에서도 맞는다.

CRX(UART) 와 다른 점
  - 줄 형식: 기기 syslog 는 'Oct 16 06:03:26 qrbx210-rbx user.notice dr: 본문' 이다.
    헤더를 떼고 'dr: 본문' 으로 둔다.
  - 시각: syslog 시각은 초 단위이고 기기 시계(UTC)다. live 의 LogLine.t 는 PC 가
    줄을 받은 단조 시각이라 오프라인(기기 시각)과 해상도가 다르다.
  - 부트로더/early kernel 로그가 없다. U-Boot / Loader Start 같은 UART 전용 표식은
    시트에서 쓸 수 없다. 부팅은 '(LogWriter) BOOT' 로 판정한다.
  - 재부팅하면 adb 가 끊긴다. AdbLogSource 가 스스로 다시 붙는다.
"""

from __future__ import annotations

import datetime as dt
import gzip
import queue
import re
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path

# 'Oct 16 06:03:26 qrbx210-rbx user.notice dr: 본문'
SYSLOG_RE = re.compile(
    r"^([A-Z][a-z]{2}) +(\d+) (\d\d):(\d\d):(\d\d) (\S+) (\S+\.\S+) (.*)$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# (LogWriter:1768) -> (LogWriter),  (dms4:uploader:1923) -> (dms4:uploader)
PID_RE = re.compile(r"\((\w[\w.-]*(?::[a-z_]+)?):\d+\)")
MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


def normalize(body: str) -> str:
    """색 코드를 지우고 스레드 번호(pid/tid)를 떼어 시트 VALUE 가 안정적이게 한다."""
    return PID_RE.sub(r"(\1)", ANSI_RE.sub("", body)).rstrip()


class LogLine:
    __slots__ = ("t", "text", "raw", "partial")

    def __init__(self, t: float, text: str, raw: str):
        self.partial = False
        self.t = t          # 단조 시각(초). 판정의 유일한 기준
        self.text = text    # 헤더를 뗀 정규화 본문
        self.raw = raw      # 원문

    def __repr__(self) -> str:
        return f"<{self.t:.3f} {self.text[:60]}>"


class LogSource(ABC):
    @abstractmethod
    def start(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def next_line(self, timeout: float) -> LogLine | None: ...

    @abstractmethod
    def now(self) -> float: ...


# ---------------------------------------------------------------------------
# 오프라인 재생
# ---------------------------------------------------------------------------

def _read_text(p: Path) -> str:
    data = p.read_bytes()
    for _ in range(3):                       # 'x.gz.gz' 처럼 이중 압축도 있다
        if data[:2] == b"\x1f\x8b":
            try:
                data = gzip.decompress(data)
            except Exception:                # noqa: BLE001
                break
        else:
            break
    return data.decode("utf-8", errors="replace")


def _parse_ts(m: re.Match, year: int) -> float:
    return dt.datetime(year, MONTHS.get(m.group(1), 1), int(m.group(2)),
                       int(m.group(3)), int(m.group(4)), int(m.group(5))).timestamp()


class SyslogFileSource(LogSource):
    """
    기기 syslog 파일(들)을 재생한다. 파일 하나, 폴더, 파일 목록 모두 받는다.
    여러 파일이면 첫 줄 시각 순으로 이어 붙인다(회전 번호 순서가 뒤죽박죽이다).

    t 는 첫 줄 기준 상대 시각(초). 기기 시계가 되돌아가거나 며칠씩 튀는 구간은
    단조 증가하도록 눌러둔다.
    """

    JUMP_FWD_S = 1800.0     # 이보다 크게 앞서가면 시계 보정으로 본다
    JUMP_BACK_S = 60.0      # 이보다 크게 되돌아가면 시계 보정으로 본다

    def __init__(self, path: str | Path | list, year: int = 2026):
        self.paths = path if isinstance(path, list) else [path]
        self.year = year
        self._lines: list[LogLine] = []
        self._i = 0
        self.artifact: Path | None = None

    def _files(self) -> list[Path]:
        out: list[Path] = []
        for p in map(Path, self.paths):
            if p.is_dir():
                out += [x for x in p.iterdir() if x.is_file()]
            else:
                out.append(p)
        return out

    def start(self) -> None:
        loaded = []
        for f in self._files():
            rows = []
            for raw in _read_text(f).splitlines():
                raw = raw.lstrip("﻿")
                m = SYSLOG_RE.match(raw)
                rows.append((m, raw))
            first = next((_parse_ts(m, self.year) for m, _ in rows if m), 0.0)
            loaded.append((first, f.name, rows))
        loaded.sort(key=lambda x: (x[0], x[1]))

        # 기기 시계는 TIME SYNC 로 +9시간 튀었다가 돌아오기도 한다(실측). 연속한 두 줄의
        # 시각 차가 JUMP_FWD_S 를 넘거나 JUMP_BACK_S 보다 크게 되돌아가면 시계 보정으로 보고,
        # 그 지점에서 1초만 진행한 것으로 치고 이후를 다시 이어 붙인다(off 로 재기준).
        # 몇 분짜리 정상 공백(재부팅 중 syslog 없음)은 JUMP_FWD_S 보다 작아 그대로 둔다.
        out: list[LogLine] = []
        off = 0.0                      # 보정값. t_adj = t_raw + off
        prev_raw: float | None = None
        prev_adj = 0.0
        t0: float | None = None
        for _first, _name, rows in loaded:
            for m, raw in rows:
                if not m:
                    out.append(LogLine(prev_adj, normalize(raw), raw))  # 이어지는 줄
                    continue
                t_raw = _parse_ts(m, self.year)
                if t0 is None:
                    t0 = t_raw
                if prev_raw is not None:
                    d = t_raw - prev_raw
                    if d > self.JUMP_FWD_S or d < -self.JUMP_BACK_S:
                        off = (prev_adj + 1.0) - (t_raw - t0)
                t_adj = (t_raw - t0) + off
                if t_adj < prev_adj:           # 작은 역행은 눌러 둔다
                    t_adj = prev_adj
                prev_raw, prev_adj = t_raw, t_adj
                out.append(LogLine(t_adj, normalize(m.group(8)), raw))
        self._lines = out
        self._i = 0

    def next_line(self, timeout: float) -> LogLine | None:
        # timeout 은 무시한다. 시간 판정은 LogLine.t 로 한다.
        if self._i >= len(self._lines):
            return None
        line = self._lines[self._i]
        self._i += 1
        return line

    def now(self) -> float:
        # 로그를 다 읽었으면 더 기다려도 새 줄은 오지 않는다. 시각을 무한대로 돌려
        # 남은 타임아웃 예산과 상관없이 '미검출'로 바로 끝나게 한다. (마지막 줄 시각에
        # 멈춰 있으면 타임아웃 조건이 영영 성립하지 않아 판정이 무한 루프에 빠진다.)
        if not self._lines or self._i >= len(self._lines):
            return float("inf") if self._lines else 0.0
        return self._lines[self._i].t

    def seek_start(self) -> None:
        self._i = 0

    def stop(self) -> None:
        pass


# ---------------------------------------------------------------------------
# 실시간 (adb)
# ---------------------------------------------------------------------------

LATEST_CMD = "ls -t /mnt/user0/syslog_* 2>/dev/null | grep -v '[.][0-9]*$' | head -n 1"
FILE_MARK = "@@FILE "
# 현재 부팅의 syslog 를 tail -F 하고, 재부팅으로 최신 파일이 바뀌면 새 파일을 처음부터
# 따라간다. {LAST} 는 끊기기 전에 읽던 파일 이름(처음 연결이면 빈 문자열).
# 시작 위치(n: 0 = 지금부터, +1 = 처음부터)는 기기 안에서 정한다. 처음 연결이거나 같은 파일이면 지금부터,
# 파일이 바뀌었거나(재부팅) 아직 없으면(정상 종료 뒤 이전 파일이 보관 폴더로 옮겨진 부팅 초반) 처음부터.
# 예전에는 PC 가 먼저 최신 파일을 묻고 n 을 정해서 넘겼는데, 묻는 순간과 tail 이 뜨는 순간 사이에 새 파일이
# 생기면 새 파일을 중간부터 읽어 앞부분을 잃었다(2026-11-25 XVD-014 0010506/0014540, 2초 분량).
REMOTE_TAIL = (
    "latest(){ " + LATEST_CMD + "; }; "
    "last='{LAST}'; n=0; "
    "while true; do "
    "f=$(latest); "
    "if [ -z \"$f\" ]; then if [ -n \"$last\" ]; then n=+1; fi; sleep 2; continue; fi; "
    "if [ -n \"$last\" ] && [ \"$f\" != \"$last\" ]; then n=+1; fi; "
    "echo \"@@FILE $f\"; "
    "tail -F -n $n $f & p=$!; "
    "while [ \"$(latest)\" = \"$f\" ]; do sleep 2; done; "
    "kill $p; n=+1; last=$f; "
    "done"
)
SAFE_PATH_RE = re.compile(r"^[\w/.\-]+$")


def remote_tail_cmd(last_file: str) -> str:
    """기기에서 돌릴 tail 스크립트. last_file 이 셸에 넣기 안전한 경로가 아니면 처음 연결로 취급한다."""
    last = last_file if SAFE_PATH_RE.match(last_file or "") else ""
    return REMOTE_TAIL.replace("{LAST}", last)


def adb_serials() -> list[str]:
    out = subprocess.run(["adb", "devices"], capture_output=True, text=True).stdout
    res = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            res.append(parts[0])
    return res


class AdbLogSource(LogSource):
    """
    adb 로 기기 syslog 를 읽는다. 끊기면(재부팅/USB) 스스로 재연결한다.

    LogLine.t 는 PC 가 줄을 받은 단조 시각이다. 원문은 run_dir/syslog.log 에도
    그대로 쌓는다(test_spec 의 금지 패턴 검사가 이 파일을 읽는다).
    """

    RECONNECT_WAIT_S = 2.0

    def __init__(self, serial: str, run_dir: str | Path | None = None, fota: bool = True):
        self.serial = serial
        # FOTA 가 감지되면 해당 구간을 따로 저장한다 (harness/fota.py)
        from harness.fota import FotaWatcher
        self.fota = FotaWatcher(serial) if fota else None
        self._q: queue.Queue[LogLine] = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._fh = None
        self.artifact: Path | None = None
        if run_dir is not None:
            d = Path(run_dir)
            d.mkdir(parents=True, exist_ok=True)
            self.artifact = d / "syslog.log"
        self.connected = False
        self.last_file = ""
        self.reconnects = 0

    def start(self) -> None:
        if self.artifact is not None:
            self._fh = open(self.artifact, "ab")
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _emit(self, raw: str) -> None:
        m = SYSLOG_RE.match(raw)
        body = m.group(8) if m else raw
        self._q.put(LogLine(time.monotonic(), normalize(body), raw))
        if self._fh:
            self._fh.write(raw.encode("utf-8", errors="replace") + b"\n")
            self._fh.flush()
        if self.fota:
            try:
                self.fota.feed(raw)
            except Exception as e:                                  # noqa: BLE001
                print(f"[{self.serial}] FOTA 감시 오류(무시): {e}")   # 판정에 영향을 주지 않는다

    def _run(self) -> None:
        ever_connected = False
        while not self._stop.is_set():
            if self.serial not in adb_serials():
                self.connected = False
                time.sleep(self.RECONNECT_WAIT_S)
                continue
            cmd = remote_tail_cmd(self.last_file if ever_connected else "")
            self.connected = True
            if ever_connected:
                self.reconnects += 1
            ever_connected = True
            self._proc = subprocess.Popen(
                ["adb", "-s", self.serial, "exec-out", cmd],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            for rawb in self._proc.stdout:
                raw = rawb.decode("utf-8", errors="replace").rstrip("\r\n")
                if not raw:
                    continue
                if raw.startswith(FILE_MARK):
                    self.last_file = raw[len(FILE_MARK):].strip()
                    continue
                self._emit(raw)
            self._proc.wait()
            self.connected = False
            if not self._stop.is_set():
                time.sleep(self.RECONNECT_WAIT_S)

    def next_line(self, timeout: float) -> LogLine | None:
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> int:
        """자극 직전에 큐를 비운다. 이전 TC 가 남긴 줄을 이번 결과로 보지 않게."""
        n = 0
        while True:
            try:
                self._q.get_nowait()
                n += 1
            except queue.Empty:
                return n

    def now(self) -> float:
        return time.monotonic()

    def wait_connected(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.connected:
                return True
            time.sleep(0.5)
        return self.connected

    def stop(self) -> None:
        self._stop.set()
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
        if self._fh:
            self._fh.close()
