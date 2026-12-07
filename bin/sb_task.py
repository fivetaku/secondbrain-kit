#!/usr/bin/env python3
"""윈도우 작업 스케줄러용 창 없는 실행기.

  pythonw.exe bin/sb_task.py <잡 이름> <키트 기준 스크립트 경로> [인자...]

python.exe 는 콘솔 프로그램이라 작업 스케줄러가 직접 돌리면 실행마다 검은 콘솔 창이 떠 작업 화면을 가린다
(매시간 koindex·매일 nightly, 이슈 #12). 이 실행기는 창 없는 pythonw.exe 로 떠서 실제 작업을 같은 venv 의
python.exe 로, 창 없는 콘솔(CREATE_NO_WINDOW)에서 돌린다. 야간 배치가 띄우는 단계 프로세스들도 이 숨은 콘솔을
물려받아 창이 뜨지 않는다. 출력은 logs/<잡>.task.log 에 남기고(맥 launchd 의 <잡>.launchd.log 와 같은 역할),
작업의 종료 코드를 그대로 돌려줘 작업 스케줄러의 '마지막 실행 결과'에 보이게 한다.
"""
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BIN = Path(__file__).resolve().parent
KIT = BIN.parent
sys.path.insert(0, str(BIN))
import sb_config  # noqa: E402

CREATE_NO_WINDOW = 0x08000000
LOG_MAX = 1 << 20   # 1MB 를 넘으면 직전 판 하나(.1)만 남기고 새로 쓴다 — 매시간 도는 잡의 로그가 끝없이 크지 않게


def console_python() -> str:
    """작업을 돌릴 파이썬. pythonw.exe 로 떴으면 옆의 python.exe — 표준 출력이 있어야 작업 출력이 로그에 남는다."""
    exe = Path(sys.executable)
    if exe.name.lower() == 'pythonw.exe' and exe.with_name('python.exe').exists():
        return str(exe.with_name('python.exe'))
    return str(exe)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        return 2   # pythonw 에는 stderr 가 없어 알릴 곳이 없다 — 작업 스케줄러의 결과 코드로만 남는다
    name, script, rest = args[0], args[1], args[2:]
    log = Path(sb_config.sb_path('logs', name + '.task.log'))
    log.parent.mkdir(parents=True, exist_ok=True)
    if log.exists() and log.stat().st_size > LOG_MAX:
        os.replace(str(log), str(log) + '.1')
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}
    with open(log, 'a', encoding='utf-8') as out:
        out.write('== %s %s\n' % (datetime.now().astimezone().isoformat(timespec='seconds'), name))
        out.flush()
        return subprocess.run([console_python(), str(KIT / script)] + rest, cwd=str(KIT), env=env,
                              stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                              creationflags=CREATE_NO_WINDOW if os.name == 'nt' else 0).returncode


if __name__ == '__main__':
    sys.exit(main())
