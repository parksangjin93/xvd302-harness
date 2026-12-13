"""
Windows 콘솔 보호.

클래식 콘솔은 QuickEdit 모드라서 창을 클릭(텍스트 선택)하면 그 프로세스의 출력이 멈춘다.
하니스는 print() 에서 막혀 몇십 분씩 끝나지 않은 것처럼 보일 수 있다(2026-10-20 run_all 이
테스트는 10:38 에 끝났는데 11:28 에야 끝난 것으로 나왔다). 실행하는 동안만 QuickEdit 를 끄고,
끝나면 원래 모드로 되돌린다.
"""

from __future__ import annotations

import atexit
import os


def disable_quickedit() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-10)                      # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if not k32.GetConsoleMode(h, ctypes.byref(mode)):
            return                                     # 콘솔이 아님(파이프 등) - 할 일 없음
        original = mode.value
        ENABLE_QUICK_EDIT, ENABLE_EXTENDED_FLAGS = 0x0040, 0x0080
        if original & ENABLE_QUICK_EDIT:
            k32.SetConsoleMode(h, (original & ~ENABLE_QUICK_EDIT) | ENABLE_EXTENDED_FLAGS)
            atexit.register(lambda: k32.SetConsoleMode(h, original))
    except Exception:                                  # noqa: BLE001  콘솔 보호는 부가 기능
        pass
