"""
spec_xvd302.xlsx 생성기 (최초 1회용 시드).

시트가 진실의 소스다. 이 스크립트는 첫 시트를 만들기 위한 것이고, 이후에는 엑셀을
직접 고친다. 이 스크립트를 다시 돌리면 엑셀의 수정이 덮어써지니 주의할 것.

모든 VALUE 는 기기에서 받은 실제 syslog 로 오프라인 재생해 검증한 뒤 넣는다
(CRX 에서 옛 FW 기준 값을 그대로 썼다가 전부 오탐났던 전례가 있다).
  python -m pytest test_spec.py --mode offline --replay "<로그>" -v
"""

from __future__ import annotations

from pathlib import Path

import openpyxl

from harness.spec import HEADERS

OUT = Path(__file__).with_name("spec_xvd302.xlsx")

# (TC_ID, 이름, 목적, 태그, [steps], blocked_by)
# step = (TYPE, VALUE, 설명, TIMEOUT, TIMEOUT_FROM, MATCH, FAIL)
R = "REGEX"
C = "CONTAINS"

# 스텝 순서를 가정할 수 없는 TC (ORDERED=N). 줄 순서가 실행마다 달라지는 구간.
UNORDERED = {"XVD-001"}

CASES = [
    # 순서 무관(UNORDERED). 부팅 중 스레드들이 동시에 도는 구간이라 줄 순서가 부팅마다 다르다.
    # 실측(2026-10-20): FOTA 부팅은 'NOW START RECORDING' 다음에 'Video pipeline Create' 가,
    # 셸 reboot 부팅은 반대로 'Video pipeline Create' 가 먼저 나왔다. 순서를 가정하면 오탐이 난다.
    # reboot_stimulus: 셸 reboot 은 정상 종료 경로가 아니라서 부팅 때 'PrevShutdown by ... WATCHDOG'
    #   계열이 찍힌다(아래 forbidden.yaml 의 skip_tags 참고).
    ("XVD-001", "부팅 정상 완료", "재부팅 후 앱이 기동해 녹화까지 시작하는지", "boot,reboot_stimulus",
     [
         ("ACTION", "REBOOT", "셸 reboot 후 재기동", None, "", C, None),
         # 120초는 실측(FOTA 재부팅 SHUTDOWN->BOOT 189초)보다 짧아 정상 동작이 실패로 잡힌다.
         # 셸 reboot 은 28~87초가 걸렸다(6대, 2026-10-20). 240초는 그대로 둔다.
         ("CHECK", r"\(LogWriter\) BOOT$", "앱 기동(BOOT)", 240, "ACTION", R, None),
         ("CHECK", r"\(LogWriter\) FW_VERSION XVD-302", "FW 버전 기록", 120, "ACTION", R, None),
         ("CHECK", r"\(LogWriter\) SYSTEM_DRID \d+", "장비 ID 기록", 120, "ACTION", R, None),
         ("CHECK", r"\(MICOM\) MICOM SYNCED", "MICOM 동기화", 120, "ACTION", R, None),
         ("CHECK", "NOW START RECORDING", "녹화 시작", 120, "ACTION", C, None),
         ("CHECK", "Video pipeline Create", "비디오 파이프라인 생성", 120, "ACTION", C, None),
     ], None),

    # 막혀 있다. 셸 reboot 은 정상 종료 경로를 타지 않는다: 부팅 때 'PrevShutdown by SW FAULT
    # (drapp crash)' + '(LogWriter) WATCHDOG(FAULT)' 가 찍히고 'MAIN::SHUTDOWN' 은 없다(6대 실측).
    # 'MAIN::SHUTDOWN' / '(LogWriter) SHUTDOWN(...)' 은 FOTA 나 ACC 차단 후 종료(Guard 유지 시간
    # 초과)에서만 확인됐다. 정상 종료를 일으키는 자극이 확정되기 전까지는 실행하지 않는다.
    ("XVD-002", "정상 종료 시퀀스", "앱이 정상 종료 절차를 밟는지 (자극 미확정)", "boot,unverified_live",
     [
         ("ACTION", "REBOOT", "셸 reboot", None, "", C, None),
         ("CHECK", "MAIN::SHUTDOWN", "메인 종료 진입", 120, "ACTION", C, None),
         ("CHECK", "thread shutdown complete", "스레드 종료 완료", 120, "PREV_STEP", C, None),
         ("CHECK", r"\(LogWriter\) SHUTDOWN\(", "SHUTDOWN 기록", 120, "PREV_STEP", R, None),
     ], "정상 종료 자극 미확정 (셸 reboot 은 SW FAULT 로 기록됨)"),

    # ★ 설정 의존. 소스(fw/dashcams/mcst xvd302_dev, app/src/dr_app/MicomThread.cpp OnSecond/OnPause)로 확인:
    #   ACC OFF 후 DELAYED_GUARD_MODE 초가 지나면 Guard 모드로 들어가고(그때부터 GUARD_MODE_TIMEOUT 시작),
    #   Guard 에서 GUARD_MODE_TIMEOUT 초가 지나면 LowPower(=종료)로 넘어간다.
    #   (ACTIVE_MODE_TIMEOUT 은 Guard 에서 이벤트로 깨어난 Active Guard 모드가 Guard 로 돌아가는 시간이라 ACC 차단과 무관.)
    #   이 TC 는 ACC 120초 차단 중에 'Guard 진입 → 종료 없이 복귀'를 보므로
    #     DELAYED_GUARD_MODE <= 60  (120초 안에 Guard 로 들어감)
    #     GUARD_MODE_TIMEOUT >= 121 (차단이 끝나기 전에 종료로 넘어가지 않음)
    #   를 전제로 한다. 6대는 DELAYED_GUARD_MODE=0, GUARD_MODE_TIMEOUT=86400 이다(2026-10-20 실측).
    #   코드 기본값은 DELAYED_GUARD_MODE=600 이라 기본 설정에서는 120초 안에 Guard 로 가지 않는다.
    #   전제는 XVD-005 가 확인한다. 설정이 다르면 이 TC 의 결과는 FW 결함이 아니다.
    ("XVD-003", "ACC 토글 - Guard 진입/복귀 (Guard 설정)",
     "Guard 설정(GUARD_MODE_TIMEOUT > ACC 차단 시간)에서 ACC 를 끊었다 넣으면 재부팅 없이 Guard/Active 로 전환되는지",
     "acc,setting_dependent",
     [
         ("ACTION", "ACC_BLINK:120", "PDU ACC 120초 차단 후 복귀", None, "", C, None),
         ("CHECK", r"\(MICOM\) ACC Remove", "ACC 차단 감지", 120, "ACTION", R, None),
         ("CHECK", r"Now, Active mode -> Guard mode", "Guard 모드 진입", 120, "PREV_STEP", R, None),
         # 차단 시간(120초)보다 길어야 한다. 기준이 직전 스텝(Guard 진입, ACC Remove 의 약 1초 뒤)이라
         # 120초로 두면 여유가 1초뿐이다. 이 스텝만 180초로 둔다.
         ("CHECK", r"\(MICOM\) ACC Detect", "ACC 복귀 감지", 180, "PREV_STEP", R, None),
         ("CHECK", r"Now, Guard mode -> Active mode", "Active 모드 복귀", 120, "PREV_STEP", R, None),
     ], None),   # 그룹 실행기(run_group.py)로만 실행된다. 단독 실행하면 InfraError.

    ("XVD-004", "앱 프로세스 기동", "dr_app 이 떠 있는지 (셸 직접 확인)", "smoke",
     [
         ("SHELL_CHECK", r"pidof dr_app::\d+", "dr_app PID 존재", None, "", R, None),
     ], None),

    # XVD-003 의 전제. 설정이 Guard 로 가는 값이 아니면 XVD-003 은 의미가 없다.
    ("XVD-005", "전제 설정 - Guard 모드로 가는 설정", "ACC 120초 차단 시 Guard 로 갔다 복귀하는 설정인지 (XVD-003 의 전제)",
     "setting,smoke",
     [
         # ACC 차단 후 이 시간(초)이 지나야 Guard 로 들어간다. 120초 안에 들어가려면 60 이하.
         ("SHELL_CHECK", r"grep -E '^DELAYED_GUARD_MODE=' /mnt/user0/config/setting.ini::DELAYED_GUARD_MODE=([0-9]|[1-5][0-9]|60)$",
          "DELAYED_GUARD_MODE 가 60초 이하 (120초 차단 안에 Guard 진입)", None, "", R, None),
         # Guard 가 이 시간(초) 지속되면 종료로 넘어간다. 차단(120초)보다 길어야 종료 없이 복귀한다: 121 이상.
         ("SHELL_CHECK", r"grep -E '^GUARD_MODE_TIMEOUT=' /mnt/user0/config/setting.ini::GUARD_MODE_TIMEOUT=(12[1-9]|1[3-9]\d|[2-9]\d\d|\d{4,})$",
          "GUARD_MODE_TIMEOUT 이 121초 이상 (ACC 120초 차단보다 김)", None, "", R, None),
     ], None),
]


def main() -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "SPEC"
    ws.append(HEADERS)
    for tc_id, name, purpose, tags, steps, blocked in CASES:
        ordered = "N" if tc_id in UNORDERED else "Y"
        for no, (typ, val, method, to, to_from, match, fail) in enumerate(steps, 1):
            ws.append([
                "XVD302", tc_id, "XVD", name, purpose, no, method, typ, val, fail,
                to, to_from or None, match, ordered, None, tags, None, blocked, None,
            ])
    for col, w in zip("ABCDEFGHIJKLMNOPQRS",
                      [9, 10, 9, 26, 40, 6, 28, 12, 44, 14, 9, 13, 10, 8, 8, 18, 10, 30, 20]):
        ws.column_dimensions[col].width = w
    wb.save(OUT)
    print(f"saved {OUT}  ({len(CASES)} TCs)")


if __name__ == "__main__":
    main()
