"""FOTA 자동 캡처 단위 시험. 실행: python -m pytest tests/test_fota.py --noconftest -v"""

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from harness import fota as F                                    # noqa: E402
from harness.fota import FotaWatcher                              # noqa: E402

SYS = "Oct 20 09:50:{s:02d} qrbx210-rbx user.notice dr: "


def sl(body, s=0):
    return SYS.format(s=s) + body


TRIGGER = sl("(dms4:WS:4937) ServerCmdQueue::new cmd(DOWNLOAD FW) from WS")
OLDNEW = sl("(upgrade:1) FW info OLD:1.0.1.RC2X, NEW:1.0.1.RC3X")
DONE = sl("(LogWriter:1) RecorderFWVersion : XVD-302_1.0.1.RC3X (build)")


def run(w, lines):
    for ln in lines:
        w.feed(ln)


def test_완료_저장_파일명과_구간(tmp_path):
    msgs = []
    w = FotaWatcher("0010506", say=msgs.append, save_dir=tmp_path)
    run(w, [sl("before"), TRIGGER, sl("mid1"), OLDNEW, sl("mid2"), DONE, sl("after")])
    files = list(tmp_path.glob("*.txt"))
    assert [f.name for f in files] == ["XVD-302X_1.0.1.RC2X TO XVD-302X_1.0.1.RC3X.txt"]
    text = files[0].read_text(encoding="utf-8")
    assert "ServerCmdQueue::new cmd(DOWNLOAD FW)" in text and "RecorderFWVersion" in text
    assert "before" not in text and "after" not in text          # 구간만
    assert text.splitlines()[0].startswith("[")                   # PC 시각 접두
    assert any("캡처 저장" in m for m in msgs)
    assert w.lines is None                                        # 다음 FOTA 를 기다림


def test_일반_제품은_302(tmp_path):
    w = FotaWatcher("x", say=lambda m: None, save_dir=tmp_path)
    run(w, [TRIGGER, sl("FW OLD:1.0.0.RC14, NEW:1.0.0.RC15"),
            sl("RecorderFWVersion : XVD-302_1.0.0.RC15 (b)")])
    assert [f.name for f in tmp_path.glob("*.txt")] == ["XVD-302_1.0.0.RC14 TO XVD-302_1.0.0.RC15.txt"]


def test_다른_버전_완료줄은_무시(tmp_path):
    w = FotaWatcher("x", say=lambda m: None, save_dir=tmp_path)
    run(w, [TRIGGER, OLDNEW, sl("RecorderFWVersion : XVD-302_9.9.9 (b)")])
    assert not list(tmp_path.glob("*.txt")) and w.lines is not None


def test_트리거_재시도는_마지막부터(tmp_path):
    w = FotaWatcher("x", say=lambda m: None, save_dir=tmp_path)
    run(w, [TRIGGER, sl("first-attempt"), TRIGGER, OLDNEW, DONE])
    text = next(tmp_path.glob("*.txt")).read_text(encoding="utf-8")
    assert "first-attempt" not in text


def test_트리거_없으면_저장_안함(tmp_path):
    w = FotaWatcher("x", say=lambda m: None, save_dir=tmp_path)
    run(w, [sl("a"), OLDNEW, DONE])
    assert not list(tmp_path.glob("*"))


def test_방금_저장된_같은_이름은_건너뜀(tmp_path):
    msgs = []
    w = FotaWatcher("x", say=msgs.append, save_dir=tmp_path)
    run(w, [TRIGGER, OLDNEW, DONE])                  # 다른 감시기가 방금 저장한 상황
    n = len(list(tmp_path.glob("*.txt")))
    w2 = FotaWatcher("x", say=msgs.append, save_dir=tmp_path)
    run(w2, [TRIGGER, OLDNEW, DONE])
    assert len(list(tmp_path.glob("*.txt"))) == n == 1
    assert any("이미 저장됨" in m for m in msgs)


def test_오래된_같은_이름이면_시각_붙여_저장(tmp_path):
    w = FotaWatcher("x", say=lambda m: None, save_dir=tmp_path)
    run(w, [TRIGGER, OLDNEW, DONE])
    old = next(tmp_path.glob("*.txt"))
    past = time.time() - F.DUP_WINDOW_S - 60
    os.utime(old, (past, past))
    w2 = FotaWatcher("x", say=lambda m: None, save_dir=tmp_path)
    run(w2, [TRIGGER, OLDNEW, DONE])
    names = sorted(f.name for f in tmp_path.glob("*.txt"))
    assert len(names) == 2 and any("(" in n and n.endswith(").txt") for n in names)


def test_타임아웃이면_미완료로_저장(tmp_path, monkeypatch):
    w = FotaWatcher("x", say=lambda m: None, save_dir=tmp_path)
    run(w, [TRIGGER, OLDNEW])
    monkeypatch.setattr(F, "TIMEOUT_S", -1)
    w.feed(sl("still waiting"))
    assert [f.name for f in tmp_path.glob("*.txt")] == \
        ["XVD-302X_1.0.1.RC2X TO XVD-302X_1.0.1.RC3X (미완료).txt"]


def test_T5X_방식_FW_UPGRADE_줄로_완료(tmp_path):
    # 2.0.0.T5X: RecorderFWVersion 에 버전이 없고 "F/W UPGRADE(구->신,OK)" 만 찍힌다
    w = FotaWatcher("x", say=lambda m: None, save_dir=tmp_path)
    run(w, [TRIGGER, OLDNEW,
            sl("(dms4:uploader:1) RecorderFWVersion : XVD-302_(XVD-302_;HWV-77000(08.02);ADAS-IA_1.2.27)"),
            sl("(LogWriter:1) F/W UPGRADE(1.0.1.RC2X->9.9.9,OK)")])        # 신 버전이 OLD/NEW 줄과 다르면 완료 아님
    assert not list(tmp_path.glob("*.txt"))
    w.feed(sl("(LogWriter:1) F/W UPGRADE(1.0.1.RC2X->1.0.1.RC3X,OK)"))
    assert [f.name for f in tmp_path.glob("*.txt")] == \
        ["XVD-302X_1.0.1.RC2X TO XVD-302X_1.0.1.RC3X.txt"]


def test_T5X_OLD_NEW_줄_없고_구버전_빈_경우(tmp_path):
    w = FotaWatcher("x", say=lambda m: None, save_dir=tmp_path)
    run(w, [TRIGGER, sl("(LogWriter:1661) F/W UPGRADE(->2.0.0.T5X,OK)")])
    assert [f.name for f in tmp_path.glob("*.txt")] == \
        ["XVD-302X_UNKNOWN TO XVD-302X_2.0.0.T5X.txt"]


def test_깨진_바이너리_줄의_OLD_NEW_는_무시(tmp_path):
    w = FotaWatcher("x", say=lambda m: None, save_dir=tmp_path)
    run(w, [TRIGGER, "\x00\x01 OLD:ΓΔp1�, NEW:2.0.0.T5X", OLDNEW, DONE])
    assert [f.name for f in tmp_path.glob("*.txt")] == \
        ["XVD-302X_1.0.1.RC2X TO XVD-302X_1.0.1.RC3X.txt"]


def test_AdbLogSource_emit_이_FOTA를_감시한다(tmp_path):
    from harness.logsource import AdbLogSource
    src = AdbLogSource("0010506", run_dir=tmp_path / "run")
    src.fota.save_dir = tmp_path / "fota"
    src.fota.say = lambda m: None
    for ln in (TRIGGER, OLDNEW, DONE):
        src._emit(ln)
    assert len(list((tmp_path / "fota").glob("*.txt"))) == 1
    assert AdbLogSource("x", fota=False).fota is None
