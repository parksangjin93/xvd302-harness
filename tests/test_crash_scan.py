"""
crash_scan 단위 시험.

실행: python -m pytest tests/test_crash_scan.py --noconftest -v
"""

from __future__ import annotations

from harness.crash_scan import format_lines, scan_file

L1 = "Nov 25 18:03:42 xvd302 user.notice dr: (dr_app:1607) NOW START RECORDING!!!!\n"
SEGV_GPS = "Nov 25 18:03:44 xvd302 user.notice dr: (GPS_RIL:1720) SEGV: pid is 1607 : name is GPS_RIL\n"
SEGV_INT = "Nov 25 19:13:50 xvd302 user.notice dr: (Int-normal:4638) SEGV: pid is 1588 : name is Int-normal\n"
SIG = "Nov 25 18:03:44 xvd302 user.notice dr: \x1b[32mErr (GPS_RIL:1720/MainApp.cpp:3572)\x1b[39m sig 11\n"


def write(tmp_path, parts):
    """parts: 줄 목록. 파일과 각 줄의 시작 바이트 위치를 돌려준다."""
    p = tmp_path / "syslog.log"
    offs, n = [], 0
    with p.open("wb") as f:
        for s in parts:
            b = s.encode("utf-8")
            offs.append(n)
            f.write(b)
            n += len(b)
    return p, offs, n


def test_크래시가_없으면_빈_목록(tmp_path):
    p, _, n = write(tmp_path, [L1, SIG, L1])
    assert scan_file(p, [("XVD-001", 0, n)]) == []
    assert format_lines({}) == []


def test_TC_구간_안의_크래시는_그_TC_로_적는다(tmp_path):
    p, offs, n = write(tmp_path, [L1, L1, SEGV_INT, L1])
    got = scan_file(p, [("XVD-001", 0, offs[1]), ("XVD-003", offs[1], n)])
    assert len(got) == 1
    assert got[0]["tc_id"] == "XVD-003"
    assert got[0]["thread"] == "Int-normal"
    assert got[0]["time"] == "Nov 25 19:13:50"


def test_원복_구간까지_TC_구간에_들어간다(tmp_path):
    # run_group 은 구간 끝을 설정 원복이 끝난 시점으로 잡는다. 본문 뒤에 난 크래시도 그 TC 로 나온다.
    p, offs, n = write(tmp_path, [L1, L1, L1, SEGV_GPS])
    got = scan_file(p, [("XVD-014", 0, n)])
    assert [(c["tc_id"], c["thread"]) for c in got] == [("XVD-014", "GPS_RIL")]


def test_어느_TC_구간에도_없으면_TC_사이로_적는다(tmp_path):
    p, offs, n = write(tmp_path, [L1, SEGV_GPS, L1])
    got = scan_file(p, [("XVD-001", 0, offs[1]), ("XVD-002", offs[2], n)])
    assert got[0]["tc_id"] == "TC 사이"


def test_여러_건을_모두_찾고_요약_줄을_만든다(tmp_path):
    p, offs, n = write(tmp_path, [SEGV_GPS, L1, SEGV_INT])
    got = scan_file(p, [("XVD-014", 0, offs[1]), ("XVD-003", offs[1], n)])
    assert [c["thread"] for c in got] == ["GPS_RIL", "Int-normal"]
    lines = format_lines({"0011280": got})
    assert lines[0].startswith("앱 크래시(SEGV) 2건")
    assert "0011280" in lines[1] and "GPS_RIL" in lines[1] and "XVD-014" in lines[1]


# ---- 2026-11-27: 하네스가 보낸 시그널(XVD-022 의 kill -FPE)은 크래시로 세지 않는다 ----

SIG8 = "Nov 26 08:08:54 qrbx210-rbx user.notice dr: \x1b[32mErr (dr_app:1470/MainApp.cpp:3414)\x1b[39m sig 8\n"
SEGV_APP = "Nov 26 08:08:54 qrbx210-rbx user.notice dr: (dr_app:1470) SEGV: pid is 1470 : name is dr_app\n"


def test_ACTION_값에서_보내는_시그널을_뽑는다():
    from harness.crash_scan import sent_signals
    assert sent_signals(["SHELL:kill -FPE $(pidof dr_app)"]) == {8}
    assert sent_signals(["SHELL:kill -11 123", "SHELL:kill -SIGABRT 5", "REBOOT", None]) == {11, 6}
    assert sent_signals(["SHELL:kill $(cat /tmp/harness_rss.pid)", "ACC_BLINK:15"]) == set()


def test_TC_가_보낸_시그널이면_induced_로_표시하고_건수에서_뺀다(tmp_path):
    from harness.crash_scan import real_count
    p, offs, n = write(tmp_path, [L1, SIG8, SEGV_APP, L1])
    got = scan_file(p, [("XVD-022", 0, n)], {"XVD-022": {8}})
    assert [(c["sig"], c["induced"]) for c in got] == [(8, True)]
    assert real_count({"0011389": got}) == 0
    lines = format_lines({"0011389": got})
    assert len(lines) == 1 and "크래시로 세지 않음" in lines[0] and "XVD-022" in lines[0]


def test_같은_시그널이라도_보낸_적_없는_TC_구간이면_실제_크래시다(tmp_path):
    from harness.crash_scan import real_count
    p, offs, n = write(tmp_path, [SIG8, SEGV_APP])
    got = scan_file(p, [("XVD-003", 0, n)], {"XVD-022": {8}})
    assert got[0]["induced"] is False and real_count({"s": got}) == 1


def test_보낸_것과_다른_시그널이면_실제_크래시다(tmp_path):
    p, offs, n = write(tmp_path, [SIG, SEGV_GPS])          # sig 11
    got = scan_file(p, [("XVD-022", 0, n)], {"XVD-022": {8}})
    assert (got[0]["sig"], got[0]["induced"]) == (11, False)
    assert format_lines({"s": got})[0].startswith("앱 크래시(SEGV) 1건")


def test_sig_줄과_SEGV_줄_사이에_다른_로그가_끼어도_같은_스레드면_짝을_맞춘다(tmp_path):
    # 2026-11-28 #8: sig 8 과 SEGV 사이에 adas_server 3줄이 끼어서 번호를 못 읽고 실제 크래시로 셌다
    p, offs, n = write(tmp_path, [SIG8, L1, L1, L1, L1, SEGV_APP])
    got = scan_file(p, [("XVD-022", 0, n)], {"XVD-022": {8}})
    assert (got[0]["sig"], got[0]["induced"]) == (8, True)


def test_sig_줄이_다른_스레드_것이면_쓰지_않는다(tmp_path):
    other = SIG8.replace("dr_app:1470", "dr_app:9999")
    p, offs, n = write(tmp_path, [other, SEGV_APP])
    got = scan_file(p, [("XVD-022", 0, n)], {"XVD-022": {8}})
    assert (got[0]["sig"], got[0]["induced"]) == (None, False)


def test_sig_줄이_없거나_아주_멀면_실제_크래시로_본다(tmp_path):
    p, offs, n = write(tmp_path, [SIG8] + [L1] * 80 + [SEGV_APP])
    got = scan_file(p, [("XVD-022", 0, n)], {"XVD-022": {8}})
    assert (got[0]["sig"], got[0]["induced"]) == (None, False)
    p2, _, n2 = write(tmp_path, [L1, SEGV_APP])
    assert scan_file(p2, [("XVD-022", 0, n2)], {"XVD-022": {8}})[0]["sig"] is None


# ---- 2026-11-30: 감시 항목 (무영상 재시작, VFE 오류, 워치독 재시작 등) ----

W_EXIT11 = "Nov 28 10:49:02 qrbx210-rbx user.notice dr: \x1b[32mErr (dr_app:1640/MainApp.cpp:4351)\x1b[39m drapp exit_mode:11\n"
W_EXIT1 = "Nov 28 10:49:02 qrbx210-rbx user.notice dr: \x1b[32mErr (dr_app:1640/MainApp.cpp:4351)\x1b[39m drapp exit_mode:1\n"
W_OVF = "Nov 26 23:11:54 qrbx210-rbx user.err kernel: [  249.641899] msm_isp_axi_halt: VFE1 Bus overflow detected: start recovery!\n"
W_RST = "Nov 26 08:40:24 qrbx210-rbx user.err kernel: [   18.838317] msm_vfe47_reset_hardware:833 failed: reset timeout\n"
W_WDT = "Nov 28 01:09:02 qrbx210-rbx user.notice dr: \x1b[32mErr (MICOM:1772/MicomThread.cpp:3370)\x1b[39m PrevShutdown by MICOM WATCHDOG\n"
W_SWF = "Nov 27 07:51:05 qrbx210-rbx user.notice dr: \x1b[32mErr (MICOM:1772/MicomThread.cpp:3370)\x1b[39m PrevShutdown by SW FAULT (drapp crash): 100\n"
W_KILL = "Nov 28 16:39:54 qrbx210-rbx user.notice dr: (NETWORK:1818) Network Process check\t   [Killed by signal 11(Segmentation fault)]\n"


def test_감시_항목을_종류와_TC_구간과_함께_찾는다(tmp_path):
    from harness.crash_scan import scan_watch
    p, offs, n = write(tmp_path, [L1, W_EXIT11, L1, W_OVF, W_RST, W_WDT, W_KILL])
    got = scan_watch(p, [("XVD-003", 0, offs[3]), ("XVD-017", offs[3], offs[5])])
    assert [(w["kind"], w["tc_id"]) for w in got] == [
        ("무영상 재시작(exit_mode:11)", "XVD-003"),
        ("VFE bus overflow", "XVD-017"),
        ("VFE reset timeout", "XVD-017"),
        ("직전 종료: MICOM 워치독", "TC 사이"),
        ("프로세스가 시그널로 죽음", "TC 사이"),
    ]
    assert got[0]["time"] == "Nov 28 10:49:02"


def test_영상_6초_무수신은_6초_줄만_한_번_센다(tmp_path):
    from harness.crash_scan import scan_watch
    a = "Nov 30 01:02:49 qrbx210-rbx user.notice dr: \x1b[32mErr (ENCODE:1657/EncodeThread.cpp:200)\x1b[39m No video frame from SDK for 6 secs\n"
    b = a.replace("6 secs", "7 secs")
    p, offs, n = write(tmp_path, [L1, a, b, L1])
    got = scan_watch(p, [("XVD-020", 0, n)])
    assert [(w["kind"], w["tc_id"]) for w in got] == [("영상 6초 무수신", "XVD-020")]


def test_정상_종료와_하네스가_만드는_SW_FAULT_는_감시_항목이_아니다(tmp_path):
    from harness.crash_scan import scan_watch
    p, offs, n = write(tmp_path, [W_EXIT1, W_SWF, L1])
    assert scan_watch(p, [("XVD-001", 0, n)]) == []
    assert scan_watch(None, []) == []


def test_감시_항목_요약은_종류별_한_줄에_기기별_건수를_적는다(tmp_path):
    from harness.crash_scan import format_watch, scan_watch
    p, offs, n = write(tmp_path, [W_OVF, W_OVF, W_EXIT11])
    got = scan_watch(p, [("XVD-017", 0, n)])
    lines = format_watch({"0011868": got, "0010506": got[:1]})
    assert lines[0].startswith("감시 항목 4건")
    assert any("무영상 재시작(exit_mode:11) 1건" in x and "0011868:1" in x for x in lines)
    assert any("VFE bus overflow 3건" in x and "0010506:1" in x and "0011868:2" in x and "XVD-017:3" in x for x in lines)
    assert format_watch({}) == []


def test_파일이_없으면_빈_목록(tmp_path):
    assert scan_file(tmp_path / "none.log", []) == []
    assert scan_file(None, []) == []
