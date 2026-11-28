#!/usr/bin/env python3
"""独立运行入口：把输出写进 data/service.log 再启动服务。

**为什么需要这个文件**：在终端窗口或某个后台任务里启动的进程，会随那个
窗口/任务结束而退出 —— 表现是「早上起来手机打不开了，日志最后一行还停在
昨晚」而且没有任何报错。要真正脱离，进程得由系统服务创建（WMI / 计划任务），
但那种方式没法用 shell 的 `>>` 重定向，所以这里在进程内自己把 fd 1/2
dup2 到日志文件。

用法（Windows，PowerShell）：

    $py = (Get-Command python).Source
    ([wmiclass]"Win32_Process").Create(
        '"' + $py + '" "E:\\...\\tools\\run_service.py" --host 127.0.0.1 --port 8300',
        'E:\\...\\news-nokia')

普通前台启动请继续用 start.bat 或 `python src/app.py`（能看到实时输出）。
"""

from __future__ import annotations

import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = pathlib.Path(os.environ.get("NEWS_DATA_DIR") or (ROOT / "data"))


def _redirect(path: pathlib.Path):
    """把 fd 1/2 指向日志文件，返回保持打开的句柄（不能被 GC）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
    try:
        os.dup2(fh.fileno(), 1)
        os.dup2(fh.fileno(), 2)
    except OSError:
        pass
    return fh


def main() -> int:
    log = _redirect(DATA / "service.log")
    # dup2 只管 fd；print() 用的是 sys.stdout 对象，所以两个都要换。
    # 先换再报错，否则「配置坏了」这类早期异常只会在无人看的控制台里消失。
    sys.stdout = log
    sys.stderr = log
    print("\n" + "=" * 56)
    print("  [daemon] %s 由独立进程启动，PID %d" % (
        pathlib.Path(__file__).name, os.getpid()))
    print("=" * 56)

    sys.path.insert(0, str(ROOT / "src"))
    try:
        import app
    except Exception as exc:                       # noqa: BLE001
        print("[致命] 导入失败：%s: %s" % (type(exc).__name__, exc))
        return 1
    try:
        return app.main()
    except SystemExit as exc:
        return int(exc.code or 0)
    except Exception:                              # noqa: BLE001
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
