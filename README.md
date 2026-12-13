# XVD302 자동 테스트 하니스 (adb)

CRX 하니스(`../crx-harness`)와 같은 구조입니다. `spec_xvd302.xlsx` 가 TC 의 유일한 소스이고,
pytest 함수 하나가 시트를 읽어 CHECK / ABSENT / ACTION / SHELL_CHECK 를 판정합니다.
CRX 하니스는 건드리지 않습니다(필요한 모듈만 복사했고 원본과 동기화하지 않습니다).

## CRX 와 다른 점

| | CRX | XVD302 |
|---|---|---|
| 로그 | UART | adb 로 읽는 기기 syslog (`/mnt/user0/syslog_*`) |
| 로그인 | 필요 | 없음 (adb = root 셸) |
| 시각 | PC 수신 시각 | live: PC 수신 시각 / offline: 기기 시각(UTC, 초 단위) |
| 부트로더 로그 | 있음 | **없음** (`U-Boot`, `Loader Start` 같은 표식은 못 쓴다) |
| 부팅 판정 | `(LogWriter) BOOT` | 같음 |
| ACC 자극 | PDU 4채널(기기당 1채널) | **PDU 한 채널에 3대**. 채널 그룹 단위 자극. 결과는 설정 의존 |
| 콜드부트 | 불가 | 불가 (B+ 별도 전원) |

**ACC 를 끊었을 때의 동작은 설정에 달려 있다.** 소스(`fw/dashcams/mcst` `xvd302_dev` 의
`app/src/dr_app/MicomThread.cpp`, `app/lib/Setup.cpp`)로 확인한 흐름:

| 단계 | 조건 (`/mnt/user0/config/setting.ini`) | 로그 |
|---|---|---|
| ACC OFF → **Guard** | `DELAYED_GUARD_MODE` 초가 지나면 (범위 0~86400, 코드 기본 600) | `Active mode Timeout Expired.(DELAYED_GUARD_MODE)` → `Now, Active mode -> Guard mode` → `Guard mode Timeout: N MIN` |
| Guard → **LowPower(종료)** | Guard 에서 `GUARD_MODE_TIMEOUT` 초가 지나면 (범위 0~259200, 코드 기본 86400) | `Guardmode Timeout Expired.` → `Now, Guard mode -> LowPower mode` → 종료 시퀀스 |
| Guard 중 ACC ON | 바로 복귀 | `ACC Detect!!` → `Now, Guard mode -> Active mode` |

- `ACTIVE_MODE_TIMEOUT` 은 Guard 에서 이벤트로 깨어난 Active Guard 모드가 Guard 로 돌아가는 시간이라
  ACC 차단과는 무관하다. `PARKING_MODE_ENABLE` 은 녹화 모드(주차/주행) 전환에 쓰인다.
- OBDPRO 전원 타입이면 LowPower 진입 후 케이블에 sleep 을 보내고 `DC_OFF` 를 최대 40초 기다린 뒤
  종료한다(코드상 `kObdProDcOffWaitMs`). 6대는 `RecorderPowerType : OBDPRO` 로 보인다.
- 6대 설정은 `DELAYED_GUARD_MODE=0`(코드 기본 600 이 아님), `GUARD_MODE_TIMEOUT=86400`(2026-10-20
  실측)이라서 ACC 를 끊으면 1초 만에 Guard 로 가고 24시간 동안 종료하지 않는다.
- 그래서 ACC 자극 TC 는 전제 설정을 먼저 확인한다(`XVD-005` → `XVD-003`). 기본 설정(600초)에서는
  120초 차단 안에 Guard 로 가지 않는다.
- **정상 종료 시퀀스를 ACC 로 보려면** `GUARD_MODE_TIMEOUT` 을 짧게 바꿔야 한다(0 이면 Guard 진입 직후
  종료 판단, 0~259200 범위). 설정은 앱이 읽으므로 변경 후 재부팅이 필요하다(실측: `setting.ini` 를 바꾸고
  재부팅하면 반영된다). 설정을 바꾸는 TC 는 아래 "설정 변경 TC" 의 `setting_change` 태그와 원복 가드를
  쓴다. 기기 설정을 쓰는 작업이라 새 TC 를 만들 때는 사용자 확인을 받는다.
- 셸 `reboot` 이 `PrevShutdown by SW FAULT` / `MICOM WATCHDOG` 으로 기록되는 이유(코드 `OnMicomWatchdogReset`):
  MICOM 리셋 값이 1 이면 `MICOM WATCHDOG`(앱이 MICOM 워치독을 제때 갱신하지 못함, 워치독은 60초 설정),
  그 외 값이면서 커널이 정상 종료됐으면 `SW FAULT (drapp crash)`. 셸 reboot 은 앱이 MICOM 에 정상 종료를
  알리지 않으므로 이 경로로 분류된다. 첫 reboot 에서 4대가 `MICOM WATCHDOG` 이고 부팅이 28~87초로
  늦었던 것은, 종료가 60초 워치독보다 오래 걸린 경우와 맞아떨어진다(추정, 확정 아님).
## 실행

```bash
pip install pytest pyserial openpyxl pyyaml

# 1단계: 오프라인 (기기 필요 없음). 판정식은 항상 여기서 먼저 확인한다.
python -m pytest test_spec.py --mode offline \
    --replay "samples/0010506/prev_boot_tail.gz;samples/0010506/boot_2026_10_16_06_03_22.55.log" \
    -k "XVD-001 or XVD-002" -v

# 자극 수단이 없어 live 에서 못 돌리는 TC(BLOCKED_BY)의 VALUE 확인
python -m pytest test_spec.py --mode offline --run-blocked -k XVD-003 \
    --replay "samples/0010506/archive/syslog_2026_10_07_08_32_40.64_crashed.gz"

# 2단계: live (adb). 어떤 기기를 쓰는지 --dut 로 지정한다.
python -m pytest test_spec.py --mode live --dut xvd_0010506 -v
```

기기에서 로그를 받는 법(읽기 전용):
`adb -s <시리얼> pull /mnt/user0/syslog/. <폴더>` (이전 부팅들의 gz),
`adb -s <시리얼> pull /mnt/user0/syslog_<부팅시각>.<N> <파일>` (현재 부팅의 회전 파일).
상시 기록은 `../crx-continuous/adb_console.py` / `adb_web_view.py` 가 한다.

## 첫 live 전체 실행에서 알게 된 것 (2026-10-20, 6대)

| TC | 결과 | 원인 |
|---|---|---|
| XVD-001 부팅 | 6대 FAIL → 수정 | 시트의 순서 가정이 틀림. 부팅 중 `Video pipeline Create` 와 `NOW START RECORDING` 은 순서가 부팅마다 다르다(FOTA 부팅은 뒤, 셸 reboot 부팅은 앞). 순서 무관(ORDERED=N)으로 바꿈 |
| XVD-002 종료 | 6대 FAIL → BLOCKED | 셸 `reboot` 은 정상 종료 경로가 아니다. 부팅 때 `PrevShutdown by SW FAULT (drapp crash)` + `WATCHDOG(FAULT)` 가 찍히고 `MAIN::SHUTDOWN` 은 없다. 정상 종료를 일으키는 자극이 확정될 때까지 막아 둠 → 2026-11-25 `GUARD_MODE_TIMEOUT=0` + `ACC_SHUTDOWN:60` 으로 다시 써서 해제(ch1 3대 PASS) |
| XVD-003 ACC 120초 | 6대 PASS | |
| XVD-004/005 | 6대 PASS | |

- **관찰(결함 여부 판단 보류)**: 같은 셸 `reboot` 인데 첫 번째에는 6대 중 4대(0013567, 0010506,
  0011868, 0014540)가 `PrevShutdown by MICOM WATCHDOG`, 2대가 `SW FAULT` 로 부팅했고, 두 번째에는
  6대 모두 `SW FAULT` 였다. 워치독 쪽이 재부팅이 더 늦었다(명령 후 BOOT 까지 28~87초).
  셸 reboot 이 종료에 걸려 MICOM 워치독 리셋이 된 것일 수 있다. 표본이 작다(6대 x 2회).
- `reboot_stimulus` 태그가 붙은 TC 는 금지 패턴 중 `skip_tags: [reboot_stimulus]` 가 걸린 것
  (PrevShutdown 비정상 종료 계열)을 검사하지 않는다. 그 TC 에서는 자극의 성질상 나온다.
  태그가 없는 TC 에서는 여전히 검출된다(양성 검증함).
- 콘솔을 클릭하면 출력이 멈추는 QuickEdit 때문에 테스트는 8분 만에 끝났는데 58분으로 보였다.
  `harness/console.py` 가 실행하는 동안 QuickEdit 를 끈다. 소요 시간도 프로세스 종료 시각으로 잰다.
- 정상 종료 경로(`MAIN::SHUTDOWN`, `(LogWriter) SHUTDOWN(...)`)는 FOTA 와 ACC 차단 후 종료에서만
  확인됐다. 이 경로를 live 로 유발하려면 설정(GUARD_MODE_TIMEOUT 등)을 바꾸는 TC 가 필요하다.

## 6대 전체 실행 (live)

```bash
python run_all.py --check            # 전원 조작 없음. 두 그룹 연결/PDU 사전 점검
python run_all.py -k XVD-005         # 읽기 전용 TC 를 6대가 동시에 (자극 없음)
python run_all.py                    # 자극 TC 가 있으면 계획만 보여주고 멈춘다 (exit 3)
python run_all.py --yes              # 6대 전체, 실행 가능한 TC 전부 (재부팅/ACC 포함)
python run_all.py --yes --only ch1   # 한 그룹만 / --serial 이면 그룹을 순차로
```
- 그룹(ch1, ch2)별로 `run_group.py` 프로세스를 병렬로 띄우고 결과를 한 표로 합친다
  (`artifacts/_runs/<시각>/summary_all.txt`, 그룹별 `.out`/`.json`).
- 재부팅/ACC 자극이 들어 있는 TC 는 `--yes` 없이는 시작하지 않는다.
- 표 아래 "해석"이 원인 후보를 알려 준다: 6대 모두 실패 = FW 결함 후보 / 한 그룹 3대만 실패 =
  채널 전원·배선 또는 그룹 공통 요인 / 한 대만 실패 = 개체 문제 / 장비 오류 = FW 결함 아님.
- 소요 시간 추정(실측 아님): XVD-001·002 가 각각 재부팅 1회(FOTA 재부팅 기준 약 3분 이상),
  XVD-003 은 ACC 120초 차단 + 복귀. 합쳐 10~15분 이상 걸릴 수 있다.

## 채널 그룹 실행 (live)

한 PDU 채널에 3대가 묶여 있어서 live 는 채널 그룹 단위로 돌린다.

```bash
python run_group.py --group ch1 --check      # 전원은 안 건드린다. 연결/PDU 사전 점검만
python run_group.py --group ch1 -k XVD-004   # TC 하나를 3대가 동시에
python run_group.py --group ch2              # 그룹의 실행 가능한 TC 전부
```
- ch1 = 0011280/0011389/0013567, ch2 = 0010506/0011868/0014540. 두 그룹은 서로 독립이라
  프로세스를 따로 띄워 병렬로 돌려도 된다.
- 같은 TC 를 3대가 같은 순서로 진행하고, ACC 자극 스텝에서 `harness/group.py` 의 `GroupSync` 가
  전원을 그룹당 한 번만 조작한다(전원 차단 → 각자 `ACC Remove` 확인 → 차단 시간 유지 → 복구 →
  각자 `ACC Detect` 확인). 어떤 실패 경로에서도 끊은 전원은 다시 올린다.
- `AdbDut` 은 그룹 없이는 ACC 자극을 거부한다(단독 실행하면 같은 채널의 다른 2대를 끊는다).
- 결과 해석: 3대 모두 실패 = 확실한 FW 결함 후보 / 1대만 실패 = 개체 문제 / 매번 다른 대가 실패 =
  테스트 불안정.
- 단위 시험(가짜 기기/PDU): `python -m pytest tests/test_group.py --noconftest -v`

실행 전 확인할 것: ① 이 PDU 채널을 쓰는 에이징이 돌고 있지 않은지 ② 설정이 Guard 로 가는 값인지
(`XVD-005`). 지금 6대는 모두 `GUARD_MODE_TIMEOUT` 이 121초 이상이라 통과한다(2026-10-20).

## 시트

컬럼과 규칙은 CRX 와 같다(`TYPE` / `VALUE` / `FAIL` / `TIMEOUT` / `TIMEOUT_FROM` / `ORDERED` / `BLOCKED_BY` ...).
`build_spec.py` 는 첫 시트를 만드는 시드다. 만든 뒤에는 엑셀을 직접 고치고, 이 스크립트를
다시 돌리지 않는다(수정이 덮어써진다).

VALUE 는 정규화된 줄에 대해 매칭한다. `harness/logsource.normalize()`:
색 코드를 지우고 스레드 번호를 뗀다 → `(LogWriter:1768) BOOT` 가 `(LogWriter) BOOT` 이 된다.

자극: `REBOOT`(셸 reboot 후 BOOT 까지 대기), `SHELL:<명령>`, `WAIT:<초>`,
`ACC_BLINK:<초>`(PDU 필요 — 아래 참고).

## 새 TC 를 추가할 때 (CRX 에서 얻은 교훈)

1. 실제 로그로 VALUE 를 검증한 뒤 넣는다. 옛 FW 기준 값을 그대로 쓰면 전부 오탐이 난다.
2. 오프라인에서 **통과**만 보지 말고 **실패해야 하는 입력으로 실패하는지**도 본다.
   (로그에 부팅이 없을 때 부팅 TC 가 FAIL, 워치독 로그에서 금지 패턴이 걸리는지)
3. ABSENT 는 '마지막 CHECK 가 매칭되는 순간까지'만 본다. 헤더 줄 하나만 CHECK 하면 그 뒤
   데이터 줄이 감시에서 빠진다.
4. **REBOOT 뒤에 ACTION 을 두지 않는다.** `AdbDut.do_action` 은 시작할 때마다 로그 큐를 비우고
   `action_buf`(자극 중 지나간 줄)를 초기화한다. REBOOT 다음의 ACTION(`WAIT`, `SHELL`)이 부팅 로그를
   버려서 BOOT 를 못 찾는다(live 실측). 모든 ACTION 은 CHECK 보다 먼저, 시트 순서대로 실행된다.
5. 부팅 뒤 대기가 필요하면 `SHELL_CHECK` 를 쓴다: `sleep 15; echo WAITED::WAITED`. 셸 타임아웃이 20초라
   15초씩 이어 붙인다. 대기 중 로그는 큐에 쌓인다.
6. **ABSENT 는 CHECK 가 로그를 읽는 동안에만 검사한다.** 시간 창(예: 부팅 후 90초)을 감시하려면 대기 뒤에
   `SHELL_CHECK` 로 `logger HARNESS_WINDOW_END_<이슈>` 를 남기고, 그 표식을 마지막 CHECK 로 기다린다.
7. VALUE 는 **PID 가 제거된 줄**에 매칭된다: `(dsm_server:1719)` → `(dsm_server)`. 정규식에 `:\d+` 를
   쓰지 않는다(XVD-010 의 첫 live 실행이 이것 때문에 실패했다).
8. **양성 대조를 넣는다.** ABSENT 만 있으면, 그 문구가 애초에 안 찍히는 경로를 보고 있어도 통과한다.
   설정이 적용됐음을 보이는 줄을 CHECK 로 넣는다. 예: 범위 밖 값을 보정할 때만 찍히는 `ini.cpp:758`
   Err 줄(XVD-007), `CH1_ENABLE=0` 이면 인코더 줄에 `Ch1:` 이 빠지는 것(XVD-011).
9. **로그 순서를 오프라인과 live 가 다르게 읽는다.** live 는 REBOOT 중 BOOT 까지 읽은 줄(`action_buf`)을
   CHECK 가 매번 처음부터 훑는다. 오프라인은 `PRE BOOT` 앵커 이후 줄만 읽는다. BOOT 보다 먼저 찍히는 줄은
   CHECK 를 BOOT 앞에 둔다. 재생 로그에 문구를 주입할 때는 앵커 이후에, ABSENT 구간 안에 넣는다.
10. `SHELL_CHECK` 가 있는 TC 는 오프라인에서 skip 된다. 전제 조건은 별도 TC(XVD-005/006/009 처럼)로
    분리하고, 오프라인 검증은 SHELL_CHECK 행을 뺀 사본으로 한다.
11. **소리.** 검출/알림을 켜는 TC 는 해당 `*_SOUND` 키도 0 으로 둔다(랙은 사람이 있는 공간이다).
    SEATBELT 검출을 켜면 샘플 영상이 3분 반에 68회 이벤트를 내서 알림음이 계속 난다(2026-10-22).
    `SPEAKER_VOLUME=0` 이면 `PlayAudio` 로그가 안 찍히므로 소리로만 확인되는 TC 는 자동화하지 않는다.

## 설정 변경 TC (`setting_change`)

TAG 에 `setting_change` 가 있는 TC 는 `/mnt/user0/config/setting.ini` 를 바꿔도 되는 TC 다.
`harness/setting_guard.py` 의 `SettingGuard` 가 TC 시작 전에 파일을 `setting.ini.harness_bak` 으로 백업하고,
TC 가 끝나면(통과/실패/예외 무관) 복원 → 재부팅 → `cmp` → 백업 삭제까지 한다.

- 시트에 원복 행을 두지 않는다. 순서 있는(ORDERED=Y) 스텝이 하나 실패하면 `run_tc` 가 뒤 스텝을 돌리지
  않아서, 끝에 둔 원복 행은 실패했을 때 실행되지 않는다. 가드는 TC 밖에서 항상 돈다.
- 적용 경로가 두 곳이다. 둘 다 같은 `SettingGuard` 를 쓴다.
  - pytest: `harness/setting_guard.py` 의 fixture `setting_guard` 를 `conftest.py` 가 가져오고
    `test_spec.py` 의 `check_forbidden` 이 요청한다. 금지 패턴 검사가 끝난 뒤에 복원한다.
  - `run_group.py`(`run_all.py` 포함): `run_member_tc` 가 같은 가드를 건다. 스냅샷이 실패하면 TC 를
    실행하지 않고 infra 로 처리하고, 복원이 확인되지 않으면 infra 로 처리하고 그 DUT 를 이후 TC 에서 뺀다.
- 복원이 확인되지 않으면 InfraError 가 나고 백업 파일은 남는다(수동 복원). 이전 실행이 남긴 백업이 있으면
  다음 TC 시작 때 먼저 복원한다.
- 한계: 오프라인에서는 동작하지 않는다(`shell` 이 없다). 앱이 부팅 중 `setting.ini` 를 다시 쓰면 `cmp` 가
  항상 실패하는데, 2026-10-22 실측에서는 쓰지 않았다. 복원 재부팅은 장비 로그에 `SW FAULT` /
  `WATCHDOG(FAULT)` 로 남아 모니터 집계에 섞인다. `setting.ini` 외의 파일은 건드리지 않는다.
- **SD 사본도 같이 다룬다(2026-11-23).** `/mnt/mmc0/config/setting.ini` 가 있으면 부팅 때 NAND 를 덮어쓴다.
  그래서 스냅샷 시점에 SD 사본이 있으면 같이 백업·원복·`cmp` 하고, 가드가 켜져 있는 동안 TC 의 `SHELL:` 액션이
  NAND 경로(`/mnt/user0/config/setting.ini`)를 건드리면 같은 명령을 SD 경로로 한 번 더 실행한다(이벤트
  `setting_mirror_sd`). 시트는 NAND 경로만 쓰면 된다. SD 사본이 없으면 SD 경로는 건드리지 않는다.
  - 계기: 2026-11-23 전체 실행에서 XVD-007/011/014 가 5대 모두 실패(XVD-011 재부팅 6회 모두 `Ch1: 1920x1080@30fps`).
    10/30 에 SD 사본 이름을 바꿨는데 다시 생겨 있었다.
  - 확인: 같은 날 0011280 에서 XVD-007 live PASS, 끝난 뒤 NAND·SD 모두 원래 값, 백업 파일 없음.
  - **주의:** XVD-014 는 이제 NAND·SD 를 둘 다 지운 상태로 부팅한다. 기본 파일
    `/opt/app/default_config/QX2100/0802.ini` 가 `SPEAKER_VOLUME=2` 이고 `/opt` 는 읽기 전용이라 바꿀 수 없다.
    원복까지 볼륨 2 로 뜬다(아래 볼륨 상한의 예외, 사용자 확인: 원복만 되면 된다). 2026-11-23 0011280 live PASS(51초):
    기본 파일이 `/mnt/user0/config/setting.ini` 로 복사·로드됐고 기본값 부팅은 약 30초, 끝난 뒤 NAND·SD 모두
    원래 파일(볼륨 0, 390줄)로 돌아왔다.
- **랙 볼륨 상한(2026-11-23 사용자 결정).** 소리를 확인하는 TC 는 `SPEAKER_VOLUME` 을 1(LOW) 까지만 쓰고,
  끝나면 0 으로 돌아온다(백업 복원). 가드가 켜져 있는 동안 `SHELL:` 액션에 `SPEAKER_VOLUME=2` 이상이 있으면
  명령을 기기로 보내지 않고 InfraError 로 멈춘다(`MAX_SPEAKER_VOLUME`). 검출을 켜는 TC 는 해당 `*_SOUND` 키도
  0 으로 내리고 시작한다.
- **CH1_ENABLE=0 확인(2026-11-23).** 개발팀 `test_record_params.py` 주석은 `CH#_ENABLE=0` 이면 녹화 전체가 멈추고
  `dev_reboot` 카운터가 4 에서 영구 고장 플래그가 된다고 적었지만(legacy GStreamer 경로 측정), 0011280
  (97bec2_261117X) 에서 150초 직접 감시한 결과 Ch0 만 녹화되고 SDK 에러·재시작 0건이었다. XVD-011 하네스 live PASS.
  VZ FW(0010506, VZ_d7e1ed_261117X)도 같은 방법으로 확인: Ch0 만 녹화, 녹화 파일 생성, SDK 에러·`device broken` 0건,
  원복 후 Ch0·Ch1 모두 복귀.
- 시험(가짜 DUT, 실장비 없음):
  `python -m pytest tests/test_setting_guard.py tests/test_run_group_guard.py --noconftest -p pytester -p no:cacheprovider -v`
- 이 기능으로 바꾼 파일의 원본은 `backups/setting_guard_20261022/`(`conftest.py`, `test_spec.py`, `run_group.py`),
  SD 사본 처리 이전 원본은 `backups/setting_guard_sd_20261123/`.

## 완료 이슈 회귀 TC (XVD-006 ~ XVD-022)

FW 결함 대시보드의 완료(Jira) 건을 회귀 TC 로 옮긴 것이다. 이슈 121건을 모두 분류했고 자동화 가능한 건은
12건(10%)이다. 이슈 ↔ TC 연결과 TC 가 안 되는 이유는 `../backfill/xvd302_done_classification.xlsx` 에 있다.

| TC | 이슈 | 내용 | 종류 |
|---|---|---|---|
| XVD-006 | 179 전제 | ADAS / HMW 가 켜져 있음 | SHELL_CHECK(live 전용) |
| XVD-007 | 179 (184, 87 포함) | `IVADAS_HMW_EVENT_INTERVAL_VALUE=0` → 기본값 3 으로 보정됨(`ini.cpp:758`) + 90초 동안 `ADAS thread is hang` 없음 | setting_change, REBOOT |
| XVD-008 | 219 | journald `Storage=none`, `/run/log/journal` 없음 | SHELL_CHECK |
| XVD-009 | 471 전제 | ADAS / IV DSM 이 켜져 있음 | SHELL_CHECK(live 전용) |
| XVD-010 | 471 | 재부팅 후 ADAS/DSM 서버 초기화 + 45초 동안 `fail to ivAdas` 없음 | REBOOT |
| XVD-011 | 383 | `CH1_ENABLE=0` → 인코더 줄에 `Ch1:` 없음 + 90초 동안 `No video frame` 없음 | setting_change, REBOOT. **BLOCKED 유지(2026-11-25 사유 갱신)**: 11/23~24 PC USB 멈춤의 원인은 이 TC 가 아니라 PC 의 Qualcomm USB 이더넷 드라이버(qcusbnet)가 장치 분리에서 멈춘 것. 11/25 이더넷 어댑터 6개 사용 안 함 조치 후 재발 감시 중, 며칠 무사하면 해제 |
| XVD-012 | 125, 122 (간접) | `DSM PHONE` / `ADAS FCW` 이벤트가 240초 안에 발생 | 자극 없음 |
| XVD-013 | 457 | 재부팅 직후 `Active mode Timeout Expired` / Guard 전환 없음 | REBOOT |
| XVD-014 | 494, 417 (부분) | `setting.ini` 삭제 → 기본 파일 복사·로드·기동 | setting_change, REBOOT |
| XVD-015 | 125 | `DSM DISTRACTION` 이벤트가 480초 안에 발생 | 자극 없음 |
| XVD-016 | 240, 241 (부분) | 60초 주기 로그로 ADAS 서버 생존(`is alive`), ADAS 처리율 14.5~15.5fps(`ADAS statistics.. 15.00fps`, 값은 CAPTURE `adas_fps`), DSM 서버 생존 | 자극 없음, 최대 90초 |
| XVD-017 | 402 | ACC 를 15초씩 10번 끊었다 켜서 `dr_app` 의 VmRSS 증가가 4MB 미만(수정 이전이면 약 13MB). 가드 왕복 10회도 로그로 센다. 증가량은 CAPTURE `rss_delta_kb` | **ACC 자극, run_group 전용**, 약 4분 |
| XVD-018 | 219, 81, 82 (평상시만) | 주기 로그 `MEM MemAvailable`, `tmpfs used`, `CPU TEMP`, `ADAS/DSM timing..`, `DSM statistics..` 를 읽어 값을 저장(CAPTURE `mem_available_mb`, `tmpfs_kb`, `cpu_temp_c`, `adas_algo_ms`, `dsm_fps`)하고, 그 구간에서 임계값을 넘으면 실패 | 자극 없음, 약 60~70초. 2026-11-25: RC2X 는 `SwapFree` 없이 `MEM MemAvailable:NNNMB` 만 찍어서 SwapFree 를 선택으로 바꿈. `CPU TEMP` 줄은 간격이 70~135초까지 벌어질 때가 있어 90초 대기로는 가끔 놓친다(#1 1회) |
| XVD-019 | 58 (RC10X 재발 포함) | Score 가 0 이 아닌 `DSM Event: PHONE\d(n)` 한 번 이상(480초), 값이 0 이 아닌 `ADAS Event: HMW\d(n)` 한 번 이상(900초), TC 구간에 `HMW\d(0)` 없음. PHONE 의 (0) 은 약 11% 섞이는 게 정상이라 ABSENT 로 걸지 않는다 | 자극 없음, 보통 2~3분, 최대 15분 |
| XVD-020 | 657, 664 | 셸 reboot 후 `SYSTEM_DRID`(NAND) = `mImei`(모뎀) = `Correcting IMEI` 값이고 Luhn 통과(기기 안에서 비교하는 SHELL_CHECK). `AT echo mismatch` / `IMEI read rejected` / `IMEI unavailable` 없음 | REBOOT + SHELL_CHECK, 약 30초 |
| XVD-021 | 618 | `/opt/app` ELF 중 `.dynsym` 에 malloc/free/calloc/realloc 을 정의(내보내기)한 파일 0개. 검사 스크립트를 base64 로 넣어 기기 python3 로 돌린다 | SHELL_CHECK(정적), 수 초. **2026-11-25 BLOCKED**: RC2X 기기에 python3·readelf·nm 이 없어 검사기가 못 돈다. PC 로 가져와 검사하는 방식으로 바꾸기 전까지 제외 |
| XVD-022 | 621, 622 | `kill -FPE` 로 dr_app 을 같은 프로세스 안에서 재시작(exit_mode:12, `.EM_REBOOT_APP_RESTART`)시킨 뒤 `(LogWriter) POLICY_UPGRADE` 쓰레기 레코드 없음. sig 8 외 시그널·`dr_app is terminated`·`BOOT` 도 실패 | SHELL 자극(signal_stimulus), 약 10초 |
| XVD-023 | 기본 | 콜드부트 `POWER_CYCLE:10`(ACC OFF→VCC OFF→ACC ON→VCC ON) 후 `System turned on by`·BOOT·SYSTEM_DRID·녹화 시작 | POWER_CYCLE, 약 2분 |
| XVD-024 | 기본 | ACC 켠 채 `VCC_BLINK:10`(B+ 소실) → 다음 부팅 `PRE BOOT: KERNEL SHUTDOWN NORMAL`·BOOT·녹화. **판정 줄 미검증**(`unverified_live`) | VCC_BLINK, 약 1.5분 |
| XVD-025 | 기본 | 오늘 normal 폴더 최신 `.mdt` 5초간 증가, 크기 0 파일(2분 이상) 없음, `.mdt`/`.mdx` 개수 같음 | SHELL_CHECK, 약 10초. Active 상태에서만 의미 |
| XVD-026 | 기본 | `codec status: audio0 ... 9~10fps`(60초 주기) + `AudioRec(tid) not responding` 없음 | 자극 없음, 최대 90초 |
| XVD-027 | 기본 | 셸 reboot 후 `/mnt/mmc0` 마운트, 이번 부팅 녹화 파일이 현지 시각(TIME_OFFSET) 시간 폴더에 있음(UTC 폴더 회귀 감시) | REBOOT + SHELL_CHECK, 약 1분 |
| XVD-028 | 기본 | 전제 GUARD≥1300 → `ACC_BLINK:1200` 동안 종료/LowPower 없음, ACC 복귀 시 Active | ACC, **약 21분**, GUARD 86400 전제 |
| XVD-029 | 기본 | 전제 GUARD≥121 → `ACC_BLINK:30` Guard 진입 시 `AudioRec: dispatch ThreadCmdExit`, 복귀 시 `AudioRec thread started`, `not responding` 없음(OBDPRO 현상 회귀 감시) | ACC, 약 1.5분, GUARD 86400 전제 |

| XVD-030 | 기본 | SD·eMMC(`/mnt/mmc0`, `/mnt/mmc1` `driving`) 최신 `.drv` 5초간 증가(실측 약 3.2KB), 크기 0 `.drv` 없음 | SHELL_CHECK, 약 15초. 11-24 ch1 PASS |
| XVD-031 | 기본 | 셸 reboot → 부팅 이벤트 `NEW Event` → `End Event` → `transfer event` → `UploadEvent(n)`(부팅 이벤트는 `receive event trigger` 줄 없이 네트워크가 붙으면 바로 올라간다. 그 줄은 주행 중 실시간 이벤트에서만 나옴, 2026-11-25 스텝 삭제). 업로드용 NEW Event 는 ADAS/DSM 감지마다가 아니라 **부팅·모드 전환 때만** 생김. 서버 수신 확인 줄은 없음 | REBOOT, 약 2~3분. 11-25 ch1 PASS |
| XVD-032 | 기본 | wlan0 IP, 게이트웨이 ping(5회 중 1회 이상), DNS(gwa.vehiclets.com), 서버 TCP(443/5443) ESTABLISHED, `network fail` 없음. 실패 사유의 BSSID 가 `7f:01` 이면 AP(인프라) 문제 | SHELL_CHECK, 약 30초. 11-24 ch2 PASS |
| XVD-033 | 기본 | `GUARD_MODE_TIMEOUT=120` → ACC 150초 차단: Guard 진입 → `Guard mode Timeout: 2 MIN` → 카운트다운 → `Guardmode Timeout Expired` → LowPower → 정상 종료, ACC ON 후 자동 부팅·녹화 | ACC_SHUTDOWN, setting_change, 약 6분 |
| XVD-034 | 기본 | `DELAYED_GUARD_MODE=60` → ACC 90초 차단: `Active -> Guard Timeout` 카운트다운 → `Active mode Timeout Expired.(DELAYED_GUARD_MODE)` → Guard, ACC 복귀 시 재부팅 없이 Active | ACC_BLINK, setting_change, 약 5분 |
| XVD-035 | 기본 | Guard 중 B+ 소실(`POWER_CYCLE:10`): `BATTERY PROTECT LOW VOLTAGE` → 정상 종료(보관 로그로 확인) → 다음 부팅 `KERNEL SHUTDOWN NORMAL`·녹화 | POWER_CYCLE, 약 2분, Guard 설정 전제 |

2026-11-24 XVD-023~029 추가(사용자 선택 A~G), XVD-030~032 추가(drv·이벤트 업로드·네트워크). XVD-025/026/032 ch2 PASS, XVD-030 ch1 PASS. 새 시트 동작 `VCC_BLINK:<초>`(harness/group.py `vcc_blink`, ACC 유지·VCC 만 차단 후 BOOT 대기, 그룹 단위). 백업 `backups/tc_add_023_029_20261124`. 첫 실행 결과로 XVD-024 판정 줄과 XVD-027 시간 폴더 판정을 확정할 것.

2026-11-25 XVD-002 를 다시 썼다(BLOCKED 해제). 자극은 `GUARD_MODE_TIMEOUT=0` + ACC 차단이다. 새 시트 동작 `ACC_SHUTDOWN:<초>`(harness/group.py `acc_shutdown`): 그룹 ACC 만 끊어 종료시키고 `ACC Remove` 를 확인한 뒤 다시 넣어 BOOT 를 기다린다(VCC 유지). 판정은 ACC Remove → `Guard mode -> LowPower mode` → `thread shutdown complete` → `SHUTDOWN(ACC OFF` → `umount ok` → `[POWER_OFF_info]` → `System Shutdown` → 다음 부팅 `KERNEL SHUTDOWN NORMAL`·BOOT·`System turned on by ACC ON`·녹화, 금지 `PRE BOOT DISK UMOUNT FAIL`·`PrevShutdown by SW FAULT`. ch1 3대 PASS(약 5분). 종료 직전 줄(`System Shutdown`)까지 adb 로 실시간 수집된다. `MAIN::SHUTDOWN` 은 Trs 레벨이라 0011280 에서만 찍혀 판정에서 뺐다. 백업 `backups/acc_shutdown_20261125`.
같은 날 오후 추가 작업 (백업 `backups/setting_guard_sdsettle_20261125`, 단위 63개):
- setting_guard: SD 마운트 대기에 "부팅 후 45초 경과" 조건을 넣었다(`SD_SETTLE_UPTIME_S`, 커널 uptime 기준). 셸 reboot 뒤 부팅은 SD 가 1~2초에 마운트됐다가 uptime 26~30초쯤(앱 기동 9~12초 뒤) IntRecovery 가 2초가량 내렸다 올려서, 마운트만 보고 넘어가면 그 틈에 'SD 사본 없음'으로 본다. 복원 재부팅 뒤 cmp 전에도 같은 대기를 한다(설정 TC 하나당 약 40초 늘어남).
- setting_guard: 복원 재부팅 뒤 비교가 실패하면 30초 쉬고 다시 본다(최대 3번, 이벤트 `setting_restore_retry`). 복원 재부팅 직후 기기가 `System turned on by WAKEUP INTERVAL` → `SHUTDOWN(WAKEUP)` 으로 한 번 더 재부팅하는 일이 있어서다(0013567 XVD-014, 원인 미상). 예전에는 그 기기가 인프라 오류로 빠져 뒤 TC 를 전부 잃었다.
- logsource: 재연결했을 때 어디서부터 읽을지를 기기 안의 스크립트(`REMOTE_TAIL`)가 정한다. 끊기기 전에 읽던 파일 이름을 넘겨서, 같은 파일이면 지금부터, 파일이 바뀌었거나 아직 없으면 처음부터 읽는다. 예전에는 PC 가 먼저 최신 파일을 묻고 시작 위치를 정했는데, (1) 정상 종료 뒤에는 이전 파일이 보관 폴더로 옮겨져 '없음'이 나오고 (2) 묻는 순간과 tail 이 뜨는 순간 사이에 새 파일이 생기면 새 파일을 중간부터 읽어서 부팅 앞부분을 잃었다(XVD-002 0010506 의 `PRE BOOT`, XVD-014 0010506/0014540 의 `CopyFile`).
- 크래시 재검색(2026-11-26, `harness/crash_scan.py`): 실행이 끝나면 기기별 로그 전체에서 `SEGV: pid is N : name is <스레드>` 를 한 번 더 찾아 그룹 요약과 `summary_all.txt` 끝에 "앱 크래시(SEGV) N건"으로 올린다. TC 의 금지 패턴 검사는 본문 구간만 봐서, 설정 원복 구간이나 TC 사이에서 난 크래시는 어느 TC 에도 안 잡혔다(11/25 야간 GPS_RIL SEGV 4건이 XVD-014 원복 구간에서 났는데 XVD-014 는 PASS). TC 판정(PASS/FAIL)은 바꾸지 않고, 크래시가 있으면 실행 종료 코드만 1 이 된다. 어느 TC 구간(원복 포함)에서 났는지 같이 적고, 구간 밖이면 "TC 사이"로 적는다. 결과 JSON 에는 `crashes` 키로 들어간다.
- setting_guard SD 재마운트 틈 대응(2026-11-26): 기기는 부팅 직후 말고도 Guard 에서 Active 로 돌아오고 5초쯤 뒤에 SD 를 2초가량 내렸다 올린다(IntRecovery). 그 틈에 스냅샷을 뜨면 SD 사본을 놓쳐서, 부팅 때 SD 사본이 NAND 를 덮어써 TC 가 바꾼 설정이 사라진다(11/25 야간 XVD-007 13건. XVD-003 의 ACC 복귀 직후라 타이밍이 겹쳤다). 그래서 (1) 'SD 사본 없음'은 3초 간격으로 3번 연속 없을 때만 인정하고 (2) SD 쪽 백업 복사·원복 복사·같은 변경 반영이 실패하면 5초 뒤 한 번 다시 한다. 재시도하면 `setting_sd_retry` 이벤트(where=exists/backup/restore/mirror)가 남는다. XVD-007 만 단독으로 돌리면 이 틈이 안 생기므로 확인은 `-k XVD-00` 처럼 XVD-003 부터 이어서 돌릴 것.
- 랙 기기 서버 업로드 설정(2026-11-26, 사용자 결정): 6대 모두 `NET_UPLOAD_EVENT=0`(이벤트 업로드 전체 끔), `NET_EVENT_IGNITION=0`, `NET_UPLOAD_EVENT_IMAGE_ADAS=0`, `NET_UPLOAD_EVENT_IMAGE_IGNITION=0`. 하네스가 재부팅과 ACC 차단을 반복해서 시험 이벤트가 서버에 쌓이는 걸 막으려는 것이다. 부팅·종료·Guard 전환 같은 전원 이벤트는 `net_dms4/main.cpp` 에서 조건 없이 업로드 대상에 들어가서(`mEventMask_ex |= IPC_EVENT_EX_POWER_MASK`) 개별 키로는 못 끄고 `NET_UPLOAD_EVENT=0` 만 막는다. 주행 기록과 위치 전송은 계속 올라간다. 그래서 XVD-031(부팅 이벤트 업로드)은 `BLOCKED_BY` 로 막아 뒀다. 기기 백업은 `setting.ini.pre_netupload_20261126`, `setting.ini.pre_uploadevent0_20261126`.
- `run_overnight.ps1` 의 '이미 도는 하네스' 판단(2026-11-26): 프로세스 이름이 아니라 `artifacts\xvd_*\*\syslog.log` 가 최근 5분 안에 갱신됐는지로 본다. 프로세스 이름으로 보면 같은 PC 의 crx 하네스(run_all.py/run_group.py)가 걸려서 crx 가 끝날 때까지 기다렸다.
- 새 FW(0cbae4_261125X / VZ_726124_261126X, 커널 4.14.117, 호스트명 qrbx210-rbx) 대응(2026-11-27). 11/26 첫 실행에서 PASS 160 / FAIL 31 / INFRA 1, 크래시 6건이 나왔고 그중 아래는 하네스·TC 쪽 원인이라 고쳤다.
  - 크래시 재검색: 앱의 시그널 핸들러는 어떤 시그널이든 `SEGV: pid is ...` 를 찍는다. XVD-022 가 일부러 보내는 `kill -FPE` 의 출력이 크래시 6건으로 올라왔다. SEGV 줄 바로 앞 `sig N` 줄에서 번호를 읽고, 그 TC 의 ACTION 이 직접 보낸 시그널이면 `induced` 로 표시해 건수와 종료 코드에서 뺀다(요약에는 "하네스가 보낸 시그널로 난 핸들러 출력 N건"으로 한 줄). 번호를 못 읽었거나 다른 TC 구간이면 실제 크래시로 센다.
  - XVD-032 4번: `netstat` 의 ESTABLISHED 가 1개 이상이거나 최근 로그 3000줄에 `http status code [200]` 이 있으면 통과. 새 FW 는 서버와 웹소켓이 붙어 있으면 그쪽으로 보내고(`Websocket API Request >>>>> : LiveTrack2`, TCP 연결 1개), 끊겨 있으면 요청마다 HTTPS 로 보낸다(TCP 연결 0개). 11/26 은 HTTPS 로 정상 전송 중인데 TCP 연결만 봐서 6대가 실패했다. 2번(게이트웨이 ping)은 AP 가 ICMP 를 간헐적으로 흘려서(10회 중 2~8회 응답) 환경 탓으로 실패할 수 있다.
  - XVD-020 5·9번: 확정 IMEI 를 `USB0, IMEI(..)` 줄에서도 받는다. `Correcting IMEI` 는 모뎀 IMEI·버전·모뎀 ID 가 저장값과 다를 때만 도는 블록 안에 있어서(`NetworkThread.cpp`), 새 FW 처럼 값이 같으면 안 찍힌다. 구 FW 는 MODEL(QCM6125) 의 모뎀 ID 가 저장값과 달라 매 부팅 찍혔다.
  - XVD-025 2번: 0바이트 파일을 그날 폴더 전체가 아니라 이번 부팅 이후 만든 것만 판정한다(`-mmin -<가동 분>`). 하네스의 셸 reboot·전원 차단 때 못 닫은 `.mdx` 가 그날 폴더에 계속 쌓여서 매번 6대가 실패했다. 그 전 것은 `PREV=` 로 출력만 한다.
  - XVD-018: `ORDERED=N`. 60초 주기로 따로 찍히는 줄들이라 순서를 강제하면 같은 초에 먼저 찍힌 `DSM statistics` 를 건너뛰고 다음 주기를 기다리다 90초를 넘긴다.
  - setting_guard: SD 쪽 백업 비교(cmp)가 재마운트 틈에 걸려 실패하면 5초 뒤 복사부터 한 번 다시 한다(`setting_sd_retry` where=backup_verify). 11/26 XVD-007 #5 가 XVD-003 의 Active 복귀 1초 뒤에 걸려 INFRA 가 됐다.
- 주말 54회차(11/27 16:50 ~ 11/30 07:32, 새 FW 2종) 뒤 반영한 것(2026-11-30, 백업 `backups\watch_reboot_20261130`):
  - 감시 항목(`harness/crash_scan.py` 의 `WATCH`): 실행 뒤 로그 전체에서 `drapp exit_mode:11/15`(영상 6초 무수신 재시작), VFE page fault / bus overflow / reset timeout, `Killed by signal`, `PrevShutdown by MICOM WATCHDOG` / `UNKNOWN REASON` 을 찾아 요약 끝에 "감시 항목 N건"으로 종류별 한 줄씩 올린다(기기별 건수, 많이 난 TC 구간). 결과 JSON 의 `watch` 키. TC 판정과 종료 코드는 바꾸지 않는다. 54회차가 "통과 9,412"로 끝났는데 무영상 재시작 3건, VFE 오버플로 15건, 워치독 재시작 17건, 네트워크 프로세스 SEGV 1건이 요약에 없었다. `PrevShutdown by SW FAULT (drapp crash)` 는 하네스의 셸 reboot·`kill -FPE` 뒤에 매번 찍히므로 넣지 않았다.
  - 크래시 재검색의 시그널 짝 맞추기: `sig N` 줄과 `SEGV` 줄을 줄 수(3줄)가 아니라 같은 스레드 id 로 맞춘다(60줄 안). 사이에 다른 프로세스 로그가 끼면 번호를 못 읽어 XVD-022 의 `kill -FPE` 가 실제 크래시로 올라왔다.
  - `AdbDut.reboot`: `sync; reboot` 가 15초 안에 안 돌아오면 INFRA 로 끝내지 않고 `reboot` 를 한 번 더 보낸 뒤 부팅을 기다린다(54회차 중 17건이 '설정 원복 실패: 셸 타임아웃'이었고 기기는 정상 재부팅됐다). 실제로 재부팅이 안 됐으면 부팅 대기 시간 초과로 드러난다.
  - XVD-017: 기록값을 `RssAnon` 에서 `RssAnon+VmSwap` 으로 바꾸고, 판정은 기록의 앞 1/4 을 버린 뒤 나머지의 앞 절반과 뒤 절반을 비교한다. 새 FW 는 zram 스왑(836MB)을 쓰고 dr_app 익명 메모리 중 8~12MB 가 스왑에 나가 있어서, `RssAnon` 만 보면 스왑으로 들고 나는 양이 증감으로 보였다(54회차 6대 248건 실패). 재부팅 없이 60회 왕복시키면 바닥이 늘지 않았다. 부팅 뒤 몇 분은 11MB → 14~17MB 로 올라가 자리를 잡으므로 앞 1/4 을 뺀다. **이 TC 로 메모리 누수라고 판단했던 11/27 의 결론은 틀렸다.**
  - XVD-030 3번: 0바이트 `.drv` 를 이번 부팅 이후 것만 판정(XVD-025 와 같은 방식). #4 에서 파일 하나가 남아 20회차 연속 실패했다.
  - XVD-032 2번: 게이트웨이 ping 은 값만 기록하고 판정하지 않는다. AP 가 ICMP 를 흘려 21건이 여기서 실패했고 4번(서버 연결)까지 못 갔다.
  - 그룹에서 한 대가 빠져도 나머지는 계속한다(`harness/group.py` 의 `Rendezvous`, 설계는 `설계안_그룹_이탈_처리_20261130.md`, 백업 `backups\group_rendezvous_20261130`). 전에는 한 대가 TC 를 먼저 끝내면(예고 없는 재부팅으로 INFRA 등) 같은 그룹의 나머지가 그 기기를 120초 기다리다 같이 INFRA 가 됐다(54회차 14건). 이제는 (R1) 기기 스레드가 TC 를 끝내면 `run_group` 이 `group.leave()` 로 모임 지점에서 빼고, (R2) 아직 도는 기기가 180초 안에 안 오면 온 기기끼리 진행하며, (R3) 그렇게 빠진 기기가 뒤늦게 오면 그 기기만 INFRA 다. (R4) PDU 조작 자체가 실패하면 전처럼 전원 복구 후 모인 기기 전부 INFRA. 전원은 여전히 그룹이 같이 끊긴다. 시간 초과로 빠진 기기는 전원 조작 이력에 `DROP <이름>` 으로 남는다. 실기기 확인: ch2 에서 XVD-017 도중 #9 를 `adb reboot` 시켰을 때 #5, #8 은 10회 왕복을 마치고 PASS, #9 만 실패.
  - XVD-017 1번: 기록 프로세스를 `/tmp/harness_rss.sh` 로 써서 `setsid` 로 띄운다. `84b136_261128X` / `VZ_a198de_261128X` 부터는 adb 명령이 끝나면 그 세션에서 띄운 백그라운드 프로세스가 같이 죽는다(기록 파일이 안 생겨 6대가 `cannot open /tmp/harness_rss.log` 로 실패). **시트에 백그라운드 명령을 새로 넣을 때는 `명령 &` 로 끝내지 말고 이 방식(스크립트 파일 + `setsid` + 뒤에 `sleep 1`)을 쓸 것.** 지금 백그라운드를 쓰는 스텝은 XVD-017 1번뿐이다.
- XVD-017 측정 방식 변경(2026-11-26): 시작/끝에 RSS 를 한 번씩 읽던 것을, 기기에서 1초마다 `RssAnon` 을 `/tmp/harness_rss.log` 에 기록하고 앞 절반과 뒤 절반의 최솟값(Guard 구간의 바닥)을 비교하게 바꿨다. 판정 문구는 `RSS_OK` / `RSS_LEAK` / `RSS_NODATA`(표본 100개 미만), 기준은 그대로 4MB. 이유: Active 에서는 dr_app 메모리가 25초에 걸쳐 10~17MB 차올랐다가 Guard 진입 때 빠진다(실측). 한 번씩 읽으면 읽는 시점에 따라 -11~+7MB 로 흩어져서 11/25 야간에 7건이 오탐으로 실패했다. 바닥은 10회 왕복 동안 6대 모두 -0.26~+0.18MB 였다. 기록 프로세스는 22번 스텝이 끄고, TC 가 도중에 끊겨 남았으면 다음 실행의 1번 스텝이 끈다.
- `run_overnight.ps1`: 끝낼 시각(기본 08:00)까지 `run_all.py --yes` 를 반복한다. 사용법은 파일 머리말 참고.
- 12/04~12/07 반복 10회 뒤 반영한 것(2026-12-07, 백업 `backups\overnight_recover_xvd022_20261207`):
  - `run_overnight.ps1` 이 회차 전에 기기가 모자라도 멈추지 않는다. 10분 기다려도 안 붙으면 `tools\recover_missing.py` 로 빠진 기기가 있는 그룹만 콜드부트(ACC OFF → 20초 → VCC OFF 10초 → ACC ON → VCC ON, `duts.yaml` 의 `recovery` 값)하고 다음 회차로 간다. 복구가 2회 연속 실패하면 멈춘다(`-MaxRecoverFails`). 이유: 기기 커널의 `UsbFfs-worker: page allocation failure` 로 adb 가 죽으면 전원을 껐다 켜야 돌아온다. 실행 중에는 `run_group` 이 그룹당 3회까지 살리지만 회차 사이에는 살릴 주체가 없어서, 12/05 03:51 에 #2 한 대 때문에 반복이 멈추고 주말을 못 돌았다. `recover_missing.py` 는 ACC/VCC 채널이 꺼져 있으면 그 그룹을 건드리지 않고, `--dry-run` 으로 무엇을 할지만 볼 수 있다. 단위 시험 `tests/test_recover_missing.py`(10개). 실기기에서 콜드부트 경로는 아직 안 돌려 봤다(6대가 다 붙어 있어 `할 일 없음` 까지만 확인).
  - XVD-022 에서 금지 스텝 `SEGV: pid is \d+ : name is (?!dr_app\b)` 를 뺐다(스텝 11 → 10개). `kill -FPE $(pidof dr_app)` 는 프로세스 앞으로 가는 시그널이라 어느 스레드가 받을지 정해져 있지 않다. 12/05 #9 에서 binder 스레드가 받아 `(binder:1536) SEGV: pid is 1535 : name is binder` 가 찍혔고 오탐으로 실패했다. 다른 스레드의 실제 크래시(sig 11 등)는 9번 스텝(`sig 8` 외 시그널 금지)과 실행 끝의 크래시 재검색이 잡는다. 12/04~12/07 의 XVD-022 58회 구간에 대조: 옛 스텝은 1회(위 오탐) 걸리고 9번 스텝은 0회.
- 12/07~12/08 반복 11회 뒤 반영한 것(2026-12-08, 백업 `backups\recover_settle_20261208`):
  - 실행 중 콜드부트 복구(`run_group.recover_group`) 뒤에 그룹 전체를 기다린다. 전에는 빠졌던 기기의 adb 만 붙으면 바로 다음 TC 로 갔다. 이제 ① 같이 꺼졌던 나머지 기기의 adb 도 기다리고 ② 돌아온 기기 모두의 uptime 이 `duts.yaml` `recovery.settle_uptime_s`(90초, 0 이면 안 기다림)를 넘은 뒤 다음 TC 를 시작한다. 이유: 12/07 회차 4 에서 XVD-020 복구 직후 XVD-022 가 #2 는 `BOOT` 1초 뒤, #4 는 `BOOT` 9초 전에 시작해 둘 다 실패했고, 회차 1 에서는 XVD-007 복구 직후 XVD-008 이 같이 꺼졌던 #4 에서 `device not found` 로 실패했다. 단위 시험 `tests/test_power_cycle.py` 에 2개 추가.
  - XVD-018 의 `tmpfs used` 값은 거의 전부가 tmpfs 가 아니라 `/overlay` 파티션(`/dev/mmcblk0p70`, 248MB, `/etc`·`/data`·`/cache` 오버레이의 위층) 사용량이다. 12/08 실측: 3대 모두 `tmpfs used` = `df /data` 의 Used + 3,468KB(`/run`·`/tmp` 등 진짜 tmpfs 합). `df` 가 이 파티션을 `tmpfs ... /etc/machine-id` 줄로도 보여 줘서 앱의 합계에 들어가는 것으로 보인다. 이 값이 큰 기기는 `/data/coredump` 에 코어 파일이 쌓인 것이다(`core_pattern=/data/coredump/core.%e`, 프로세스 이름당 1개로 덮어씀). 12/08 기준 #8 108MB, #5 94MB. 코어를 지우기 전에는 XVD-018 이 계속 실패한다.
- 12/08~12/10 반복 29회(ch1 2.0.1.RC3X / ch2 1.0.3.RC1X) 뒤 반영한 것(2026-12-10, 백업 `backups\xvd010_overnight_enc_20261210`):
  - XVD-010 금지 스텝을 `fail to ivAdas` → `fail to ivAdas(?!_GetTrafficLightParams\b)`(REGEX)로 바꿨다. `fail to ivAdas_GetTrafficLightParams: 20` 은 ADAS 서버가 뜰 때마다 1줄 찍히는 별건(결함 후보 6·13번)이고, 이번에는 두 FW 6대 모두에서 나와 XVD-010 이 173/173 실패했다. 그 줄 9,651개 중 기동당 2줄 이상은 15회뿐이고 다른 ivAdas 에러는 0줄이다. XVD302-471 의 원래 서명(`GetTrafficLightsOutputEvent` 반복)은 그대로 잡는다.
  - XVD-022 앞에 부팅 안정 대기 ACTION 4개를 넣었다(uptime 90초까지, 한 줄 최대 25초, 이미 지났으면 바로 넘어감). 스텝 10 → 14개. 앞 TC(XVD-020) 재부팅 직후라 시그널이 172회 전부 uptime 20~40초에 들어갔고, 실패 4회가 모두 이 경우였다(#1 2.0.1.RC3X 3회: 재시작 뒤 `mmc0Probe ... failed to terminate` 로 재부팅 등). 이 현상은 결함 후보 19번으로 따로 적었다.
  - `setting_guard` 원복 비교가 실패했을 때 adb 가 끊긴 경우를 따로 적는다(`adb 가 돌아오지 않아 ... 비교하지 못했다`). 전에는 모두 `백업과 다르다` 로 나왔다. 단위 시험 1개 추가.
  - `tools\recover_missing.py` 가 출력 인코딩을 utf-8 로 바꾸지 않는다. `run_overnight.ps1` 이 cp949 로 읽어서 overnight.log 에 한글이 깨졌다(12/08 22:28). 이 파일은 백업 전에 고쳤다(바뀐 곳은 `reconfigure` 의 `encoding="utf-8"` 인자 하나).
- XVD302-672(XT)/725(VZ) 확인용으로 종료 사유 스텝을 넣었다(2026-12-14, 백업 `backups\powerloss_672_725_20261214`). 수정 FW 는 B+ 차단 종료를 `(LogWriter) SHUTDOWN(POWER LOSS)` 로 남긴다(`SystemLog.hh` shutdownby 6).
  - XVD-002 13번: 직전 부팅 로그의 마지막 SHUTDOWN 사유가 `ACC OFF` 인지(POWER LOSS 가 아님).
  - XVD-035 9번: 사유가 `POWER LOSS` 인지.
  - XVD-024: 1번에 직전 로그 이름 표식 ACTION, 6번에 사유가 `POWER LOSS` 인지. SHELL_CHECK 때문에 ORDERED 를 N → Y 로 바꿨다(PRE BOOT → BOOT → 녹화 순서는 XVD-035 와 같다).
  - 사유는 `zcat <직전>.gz | grep -o 'LogWriter:[0-9]*) SHUTDOWN([A-Z ,]*' | tail -n 1` 로 읽는다. 수정 전 FW(2.0.1.RC3X, 1.0.3.RC1X 등)는 B+ 차단도 `ACC OFF, KEY UNLOCK` 으로 남아 XVD-024/035 의 이 스텝이 실패한다.
- XVD-033 Guard 타임아웃 만료 종료(`GUARD_MODE_TIMEOUT=120`, `ACC_SHUTDOWN:150`), XVD-034 지연 Guard(`DELAYED_GUARD_MODE=60`, `ACC_BLINK:90`), XVD-035 Guard 중 B+ 소실(`POWER_CYCLE:10`, `BATTERY PROTECT LOW VOLTAGE` → 정상 종료) 추가.
- 종료 직전 1초 안의 줄(SHUTDOWN 기록·`umount ok`·`[POWER_OFF_info]`·`System Shutdown`)은 adb 가 먼저 끊겨 실시간으로 못 받을 때가 있다(XVD-033 첫 실행 0011280). XVD-002/033/035 는 자극 직전에 현재 syslog 파일 이름을 `/mnt/user0/.harness_prevlog` 에 적어 두고, 부팅 후 `/mnt/user0/syslog/<이름>.gz` 를 SHELL_CHECK 로 읽어 판정한다(비정상 종료면 `_crashed.gz` 라 실패). 표식 파일은 판정 스텝이 지운다.

같은 날 0011280 수동 시험으로 확보한 로그: `GUARD_MODE_TIMEOUT=120` → `@@ Guard mode Timeout: 2 MIN`, `@@@ Guard -> Low Power Timeout: after N`, 121초 뒤 `@@ Guardmode Timeout Expired.` → 정상 종료. `DELAYED_GUARD_MODE=60` → ACC Remove 뒤 녹화 유지, `@@@ Active -> Guard Timeout: after N SEC`, 61초 뒤 `@@ Active mode Timeout Expired.(DELAYED_GUARD_MODE)` → Guard. 셸 reboot 뒤 부팅은 9~11초쯤 IntRecovery 가 SD 를 2초가량 내렸다 다시 올린다(이때 SD 파일이 안 보인다).

XVD-018 임계값(2~3시간 가동한 4대의 실측에 여유를 둔 값): MemAvailable 250MB 미만 실패(실측 부팅 직후 최저 299, 평상시 370~394), tmpfs 16MB 이상 실패(실측 5.8~7.8),
CPU 90도 이상 실패(실측 62~83), ADAS 평균 15ms 이상·miss 5% 이상 실패(실측 7.5~9.8ms, 1% 이하),
DSM 평균 250ms 이상·miss 5% 이상 실패(실측 54~151ms, 1% 이하), `BUFFER_FULL`·`get ready to turn OFF` 한 줄이라도 있으면 실패.
`ADAS timing` 과 `DSM timing` 은 값이 크게 달라서(DSM 은 평균 약 105ms) 규칙을 줄 이름으로 한정했다. Highloading 같은 부하 조건은 만들지 않으므로
평상시 감시일 뿐이고 XVD302-81/82 의 부하 재현은 아니다.

- 한계: 수정 이전 FW 가 이 장비에 없어서 "버그 FW 에서 실제로 FAIL 한다"는 실행으로 확인하지 못했다.
  오프라인에서 문구를 지우거나 주입한 로그로 판정식만 확인했다.
- XVD-014 는 기본 파일의 내용이 Xirgo 정의와 같은지는 보지 않는다(외부 기준 파일 필요). 로드 경로만 본다.
- XVD-019 의 HMW 괄호 값(실측 2~4)이 DRV EXTRA 의 T2.12 ahead distance 와 같은 값인지는 확인하지 못했다. 재발 로그가 `HMW2(0)` 이라
  같을 가능성이 높지만 추정이다. DRV 값 판정은 수동 TC(`../backfill/manual_tc_xvd302_batch1.xlsx` XVD-M-010)로 남겼다.
  2026-11-23 오프라인 확인: 0013567 11/16 로그 3만 줄로 정상 PASS, HMW 한 줄을 (0) 으로 바꾸면 ABSENT FAIL, PHONE Score 를 모두 (0) 으로 바꾸면 step1 FAIL. live 는 아직 안 돌렸다.
- XVD-020: 2026-11-23 0011280(97bec2_261117X) live PASS. 랙은 SIM 이 없어(`AT+CIMI` → ERROR) IMSI 가 끼어드는 조건 자체는
  재현하지 못한다. 회귀 감시용이다. IMSI 주입·Luhn 오류·빈 값 출력으로 판정식만 오프라인 확인했다.
  `SHELL_CHECK` 는 ORDERED=Y 인 TC 에서만 동작한다(N 이면 셸 명령이 정규식으로 컴파일돼 에러).
- XVD-021: 2026-11-23 0011280·0010506(VZ_d7e1ed_261117X) live PASS(ELF 17개, 0개). 양성 대조로 같은 검사기를 `/lib/libc.so.6`
  에 돌리면 4개 모두 검출한다. 수정 전 빌드(11개)와의 대조는 못 했다. 검사한 ELF 가 10개 미만이면 실패로 본다(아무것도 못 읽은 경우 방지).
- XVD-022: 버그는 같은 프로세스 안의 앱 재시작에서만 난다(부팅 직후 첫 기동은 안 남). 그래서 ACC ON/OFF·셸 reboot 으로는
  경로를 못 탄다(11/18 ON/OFF 26사이클 0건은 회귀 확인일 뿐). 2026-11-13 02:56 UTC 서버발 앱 재시작 때 수정 전 FW 4대 모두
  `POLICY_UPGRADE(0xA9,...,0xD7)` 가 실제로 찍혔고, 이 로그로 오프라인 FAIL 을 확인했다. 2026-11-23 0011280(97bec2_261117X) live PASS.
  dr_app 핸들러가 sig 8 에도 `SEGV: pid is <pid> : name is dr_app` 을 찍어서 `config/forbidden.yaml` 의 이 패턴에
  `skip_tags: [signal_stimulus]` 를 달았다(백업 `backups/forbidden_20261123_xvd022/`). 다른 TC 에서는 그대로 금지다.
- `run_all.py --yes` 는 설정 변경/재부팅 TC(XVD-007, 010, 011, 013, 014)와 ACC 를 10번 끊는 XVD-017 때문에
  DUT 당 시간이 늘어난다. XVD-015 는 이벤트가 안 나오면 최대 8분 기다린다.
- XVD-017 은 ACC 자극이라 pytest(`test_spec.py`) 경로에서는 InfraError 가 난다(XVD-003 과 같다). `run_group` / `run_all` 로만 돌린다.
- XVD-016 에 `Trs ... readFrame ... 45km/h`(adastest.ini 속도 반영) 줄은 넣지 않았다. 이 줄은 4대 중 0013567 에서만 안 나온다
  (아래 "알려진 현상").

## 랙 DUT 는 샘플 모드로 돈다

- ADAS: `/mnt/mmc0/fs_test/adastest.ini` → `yuv_list.txt` → `fcw` 폴더, `GPSSPEED=45`.
  DSM: `/mnt/mmc0/dsm_test/list.txt` → `999.yuv`(약 1.6GB)를 반복 재생한다.
  로그에 `ADAS dev sample mode enabled`, `DSM dev sample mode enabled` 가 찍힌다.
- 하루 로그의 이벤트 수(2026-10-22, 5대): `PHONE1` 5533(5대 동일), `DISTRACTION1` 약 530~556,
  `ADAS FCW` 2481~4839, `HMW1` 약 400~570, `LDW_L` 약 270~340, `LDW_R` 0~2.
  이벤트 간격(0010506): `PHONE1` 중앙 6초 / 최대 133초, `FCW` 12 / 96, `DISTRACTION1` 218 / 351, `HMW1` 107 / 880.
- `IVDSM_SMOKE_ENABLE`, `IVDSM_SEATBELT_ENABLE`, `IVDSM_CAMTAMPER_ENABLE` 는 기본 0 이다. 켜면 샘플이
  SEATBELT 를 3분 반에 68회, SMOKING 을 2회 낸다. 샘플의 정답(실제 착용·흡연 여부)을 모르니 오탐 판정은
  못 하고, 알림음이 계속 난다.
- `PHONE1` 이벤트의 약 11% 가 점수 0(`PHONE1(0)`)이다. 사용자 확인 결과 이상 없음(XVD302-58).
- 부팅마다 약 20초에 `New Systemwarning: 4` 와 경고음이 한 번 나온다(5대 공통, `SYSTEMWARNING_SOUND=1`).
  전원 구성상 Aux 입력이 실제로 없을 수 있어 XVD302-94 와 같은 증상인지 판정하지 못했다.

## 알려진 현상 (2026-10-23 관찰, 원인은 확정하지 못했다)

- **0013567 만 `Trs` 수준 로그가 0건이다.** 같은 FW(`XVD-302_1.0.1.RC3X`)·같은 `setting.ini`(4대 diff 0줄)·같은
  샘플 파일(md5 동일)인데 나머지 3대는 `Trs (...)` 줄이 각각 1400건 이상(대부분 `adas_server`의 `AdasSampleReader`)이다.
  소스 `app/include/debug.h` 에서 `dbg_trace` 는 `dbg_trace_all` 이 켜졌을 때만 출력하는데(`app/lib/debug.cpp` 의
  `trace_all()`), `app/` 안에 호출처가 없어 무엇이 켜는지 모른다. `Trs` 줄에 의존하는 TC 는 이 장비에서 실패한다.
- **Guard 진입 중 `dr_app` 크래시 1건.** XVD-017 을 4대에서 돌릴 때 0011868 의 10번째 Guard 진입에서
  `SEGV: pid is 1640 : name is Int-normal` → `media_server: shutdown` → `dr_app is terminated... return code(255)` →
  `System Shutdown` 이 찍히고 ACC 가 돌아온 뒤 재부팅했다. 저장된 하네스 로그 76MB 에서 이 SEGV 줄은 이 한 건뿐이고
  Guard 진입 69회 중 1회다. 앞의 9번은 정상이었다. TC 는 "ACC Detect 미검출"로 실패했다. 관련 가능성이 있는 Jira:
  XVD302-248(drapp 종료 시 segv), 85, 398 — 같은 건인지는 확인하지 못했다.
  `config/forbidden.yaml` 에는 앱 자체 핸들러가 찍는 `SEGV: pid is` 줄이 없어서 이번에는 "ACC Detect 미검출"로만 보고됐다.
  **2026-10-23 이 패턴을 금지 패턴에 추가했다**(백업 `backups/forbidden_20261023/forbidden.yaml`). 저장된 로그 54개 파일에서
  이 크래시 1건 외에는 히트가 없었다. 로그 발췌와 정리는 `../backfill/crash_report_xvd302_guard_int-normal_segv.md`.
- **셸 reboot 직후 `MAIN thread is hang 10 sec.` 가 나올 수 있다.** 2026-10-23 전체 실행의 0010506(XVD-014 의 복원 재부팅)에서
  부팅 44초 무렵 `Disk Recovery...`(셸 reboot 이 정상 종료가 아니라서 SD 점검) 직후 한 번 찍혔다. 재부팅을 일으키는 `thread is hang 60 sec` 와는
  다른 10초 경고이므로 금지 패턴을 만들 때 `thread is hang 60 sec` 로 한정해야 한다.

## 금지 패턴

`config/forbidden.yaml` 은 모든 TC 에 자동 적용된다. 과거 로그 200시간(5.49M줄)에서 기본 8종은
0건이라 정상 상태에서 오탐이 없다. XVD302 전용으로 MICOM 워치독 재부팅 2종을 추가했다.
예외는 `config/known_issues.yaml` 에 ticket 과 evidence 를 채워서만 넣는다.

2026-11-23 XVD302 완료 결함의 크래시 서명 12종을 추가했다(백업 `backups/forbidden_20261123/forbidden.yaml`).
QA 놓친 결함 분석에서 "재현이 어려웠다"·"재발"로 분류된 ON/OFF·하이로딩 크래시(365, 366, 268, 229, 408, 425, 477, 103, 173, 185 등)의
로그 문구다. 2.x 상시 로그와 하네스 로그 98개 파일(468만 줄)에서 12종 모두 0건이었다.
- `fail to ivAdas` 는 넣지 않았다. 2.x 에서 전 기기에 상시로 찍힌다(XVD-010 이 따로 FAIL 로 잡는다). 고쳐지면 그때 넣는다.
- `thread is hang` 은 `60 sec` 로 한정했다. 10 sec 경고는 정상 동작 중에도 나온다(위 "알려진 현상").

### 에이징 로그 스캔 (`tools/scan_crash_logs.py`)

하네스는 ON/OFF 에이징을 직접 돌리지 않는다. 에이징·하이로딩·adb 상시 로그는 이 스크립트로 같은 금지 패턴을 훑는다.
패턴은 `forbidden.yaml` 하나만 고치면 하네스와 스크립트에 같이 반영된다.

```
python tools/scan_crash_logs.py C:\Users\HW-RACK\Desktop\log\adb\*\2026-11-18\syslog.log
python tools/scan_crash_logs.py <에이징 로그 폴더> --out report.md
python tools/scan_crash_logs.py <셸 reboot 반복 로그> --skip-tag reboot_stimulus
```

- 폴더를 주면 그 아래 `*.log`, `*.txt` 를 모두 읽는다. syslog 형식과 시리얼 캡처(`[hh:mm:ss.mmm] ...`) 둘 다 받는다.
- 파일마다 BOOT 횟수와 Active→Guard 횟수를 같이 보여준다. 히트가 0 이어도 부팅이 몇 번 있었는지 보고 시험량을 판단한다.
- 히트가 있으면 종료 코드 1 을 돌려준다.
- 2026-11-18 ON/OFF 기간 상시 로그 5대(기기당 BOOT 27회): 히트 0.

## 아직 안 된 것 (우선순위 순)

1. ~~ACC 자극 TC(XVD-003) 미실행~~ — **2026-10-23 전체 실행에서 확인했다.** 연결된 4대(0010506, 0011868,
   0013567, 0014540)에서 ACC 를 약 122초 끊었다가 복구했고(`OFF ch1 @247084.88 / ON ch1 @247206.81`)
   XVD-003 이 모두 PASS 했다. 같은 채널 3대 동시 영향 때문에 실행 시간대는 계속 확인해야 한다.
   - **2026-11-24 PDU 재배선 (현재):**

     | CH | 역할 | 그룹 / 기기 |
     |---|---|---|
     | 1 | ACC | ch1: #1 0011389, #2 0013567, #4 0011280 |
     | 2 | VCC(B+) | ch1 |
     | 3 | ACC | ch2: #5 0010506, #8 0011868, #9 0014540 |
     | 4 | VCC(B+) | ch2 |

     `config/duts.yaml` 의 `pdu_channel` = ACC, `vcc_channel` = VCC. `pdu.allowed_channels: [1, 2, 3, 4]`
     (코드 `DEFAULT_ALLOWED_CHANNELS` 도 {1,2,3,4}, CH5~8 은 계속 막힘). 근거는 `config/pdu_map.json`.
   - 1단계(적용됨): ACC 자극은 `pdu_channel` 만 끊는다. VCC 는 실행 전 ON 인지 확인만 하고 끊지 않는다.
     안전장치: `vcc_channel` 이 없는 설정(옛 배선 기준)은 실행 거부, ACC 채널 별칭에 "VCC" 가 있으면 거부,
     별칭 대조 `pdu_alias: "XVD302 ACC"` / `vcc_alias: "XVD302 VCC"`. 시험 `tests/test_pdu_wiring.py`.
     옛 4대 설정 `artifacts/duts_4units.yaml` 은 `.old_wiring_20261124` 로 이름을 바꿔 막았다. 백업 `backups/pdu_accvcc_20261124`.
   - ch2 그룹은 ACC 로 종료된 뒤에는 VCC 를 다시 넣어도 ACC 를 한 번 더 끊었다 켜야 부팅됐다(ch1 은 VCC 만으로 부팅).
     ACC 켠 채로 VCC 만 끊으면 기기가 B+ 소실을 감지해 약 4초 만에 스스로 정상 종료하고
     (`dr_app [POWER_OFF_info]`, `PM: POWER OFF by RAW_XVDD_SHD`), VCC 가 돌아오면 자동 부팅한다(CH4 실측).
   - **2단계(적용됨) 시트 ACTION `POWER_CYCLE:<초>`** — 그룹당 한 번만
     ACC OFF → `power_cycle_pre_s`(30초, 정상 종료 대기) → VCC OFF → `<초>` → ACC ON → 2초 → **VCC ON(맨 마지막)**, 그 뒤 각자 BOOT 대기.
     실패해도 `ensure_on` 이 ACC 를 먼저, VCC 를 나중에 올린다. `run_group.py` 그룹 실행에서만 쓸 수 있다.
     VCC 마지막으로 바꾼 이유(2026-11-24 11:40): PC 재부팅 후 콜드부트에서 ch2 가 'VCC ON → ACC ON' 과 추가 ACC 토글로도
     부팅하지 않았고, ACC 켠 상태에서 VCC 를 다시 넣자 바로 부팅했다(ch1 도 이 순서로 부팅). 백업 `backups/pdu_vcclast_20261124`.
   - **3단계(적용됨) adb 자동 복구** — TC 가 끝날 때마다 그룹 기기의 `adb get-state` 를 본다. `adb_wait_s`(180초) 안에
     안 돌아오면 그 그룹을 콜드부트(ACC OFF → 20초 → VCC OFF 10초 → ACC ON → VCC ON)하고 `boot_wait_s`(300초) 동안 기다린다.
     같은 그룹의 정상 기기도 함께 꺼진다. 실행 한 번에 그룹당 `max_per_run`(3회)까지. 이벤트 `power_recovery` /
     `power_recovery_done`, 해당 TC 사유에 `[장비] ... 그룹 콜드부트로 복구함` 이 붙는다. 설정 `config/duts.yaml` 의 `pdu.recovery`.
     계기: 2026-11-23 밤샘에서 XVD-010/011 재부팅 뒤 4대 adb 미복귀 → 12시간 시험 0회(전원을 손으로 뽑아 복구).
     시험 `tests/test_power_cycle.py`. 백업 `backups/pdu_powercycle_20261124`.
   - 예전 대응표(2026-10-20): CH1 = ch1 ACC, CH2 = ch2 ACC. `tools/discover_pdu_map.py` 는 이제 CH1·CH3(ACC)만 끊는다.
2. 이 PDU 채널은 에이징도 쓴다(과거 ACC 토글 로그). 하니스 실행 시간대를 에이징과 겹치지 않게 잡아야 한다.
3. `XVD-002`(정상 종료 시퀀스)는 FOTA 재부팅 로그로만 검증했다. 셸 `reboot` 에서도 같은 종료
   로그가 나오는지는 실기기에서 확인이 필요하다(`unverified_live` 태그).
4. `XVD-004`(SHELL_CHECK)는 live 전용이라 오프라인에서는 skip 된다.
5. `report.py` 의 실패 로그 구간 자르기(`failures/<TC>.log`)는 CRX 줄 형식 기준이라 syslog 에서는
   구간이 정확하지 않을 수 있다.
6. 제품 구분(XVD-302 / XVD-302X)은 시트의 PRODUCT 로 아직 나누지 않았다.
7. 완료 이슈 중 ACC 그룹 자극이 필요한 3건(XVD302-402, 180, 96)은 TC 가 없다. `ACC_BLINK` 는 같은 채널 3대가
   동시에 영향받는 `run_group` 경로로만 되고 5분 넘게 기다리는 것도 있어서 시간대를 정해야 한다.
8. `run_group` 경로의 `setting_change` 는 2026-10-23 전체 실행에서 ch2 3대(0010506, 0011868, 0014540)가
   동시에 XVD-007/011/014 를 돌려 모두 PASS 했고 설정이 원복됐다(백업 파일 잔존 없음). ch1 은 0013567 한 대만
   연결돼 있었다(0011280 은 adb 에 안 잡혔고 0011389 는 원래 오프라인). 가드가 실제로 실패했을 때(스냅샷/복원
   실패)의 live 동작은 단위 시험으로만 확인했다.

### 2026-10-23 첫 전체 실행

`python run_all.py --yes` → 연결된 4대, TC 14개(XVD-002 는 blocked), **PASS 56 / FAIL 0 / INFRA 0**.
그룹별 소요 ch1 832초, ch2 905초. 실행 후 4대 모두 `setting.ini.harness_bak` 이 없고 설정이 원래 값이다.
결과표: `artifacts/_runs/2026-10-23-13시47분58초/summary_all.txt`.

## 테스트 모니터

2026-11-30: 모니터가 코어 2.6개(4개 중)를 계속 쓰던 문제를 고쳤다(백업 `backups\monitor_cpu_20261130`). `_run_dir` 가 요청마다 기기의 실행 폴더 전체(기기당 약 400개)를 돌며 파일을 확인했고, 화면이 0.4~0.5초마다 6대분을 물었다. 실행 폴더 이름이 시작 시각이라 이름순으로 가장 최근 5개만 보고, 답을 2초 동안 다시 쓴다. 수정 뒤 0.10 코어. 새 실행이 화면에 뜨는 게 최대 2초 늦는다.


`python monitor.py` -> http://127.0.0.1:8780/ (CRX 모니터와 같은 구조: events.jsonl/syslog.log 를 읽기만 함). 실시간 탭에 DUT 별 진행 + TC x DUT 결과표(통과/실패/스킵/장비 오류, 칸을 누르면 사유), 추이 탭에 실행 이력/자주 깨지는 TC. BLOCKED TC 는 run_group 이 스킵 이벤트를 남겨서 보인다.


## FOTA 자동 캡처

`harness/fota.py` 의 FotaWatcher 가 AdbLogSource 에 붙어 있어서, 하니스(run_group/run_all/pytest live)가 도는 동안 FOTA 가 감지되면(`ServerCmdQueue::new cmd(DOWNLOAD FW)` ~ `RecorderFWVersion`) 그 구간만 `<제품>_<구> TO <제품>_<신>.txt` 로 `\\fs2\TEAM_ds1\FW팀\박상진\FOTA\`(안 되면 Desktop\log)에 따로 저장한다. adb 뷰어(8779)와 동시에 돌아도 5분 안에 같은 이름이면 건너뛴다. 시험: `python -m pytest tests/test_fota.py --noconftest`.

