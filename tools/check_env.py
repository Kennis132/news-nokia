#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""news-nokia 运行环境自检。

换一台机器（同事的电脑、VPS、虚拟机、Docker）部署前先跑这个，
它会把「跑不起来的真正原因」用中文说清楚，而不是让你对着一堆 traceback 猜。

    python tools/check_env.py
    python tools/check_env.py --port 8301
    python tools/check_env.py --net            # 额外测一遍出网（约 10 秒）

为什么单独写一份、不复用 src/ 里的模块
--------------------------------------
src/ 里的代码用了 3.10 语法。如果解释器太老，import 阶段就 SyntaxError，
恰恰是最需要这份诊断的时候用不了。所以本文件只用 Python 3.6 就能跑的语法，
以便在「任何版本」上都能给出可读的结论。

退出码：0 全通过（可能有警告）／1 存在致命问题。
"""

import argparse
import json
import os
import platform
import socket
import sqlite3
import sys
import tempfile
import time

MIN_PY = (3, 10)
OK, WARN, FAIL = "OK", "WARN", "FAIL"

# 逐项结果：(级别, 项目, 说明, 修复建议)
ROWS = []


def add(level, item, msg, fix=""):
    ROWS.append((level, item, msg, fix))


# ---------------------------------------------------------------- 各项检查

def check_python():
    v = sys.version_info
    ver = "%d.%d.%d" % (v[0], v[1], v[2])
    exe = sys.executable or "(未知)"
    if v[:2] >= MIN_PY:
        add(OK, "Python 版本", "%s  (%s)" % (ver, exe))
    else:
        add(FAIL, "Python 版本", "%s 低于要求的 %d.%d" % (ver, MIN_PY[0], MIN_PY[1]),
            "装 Python %d.%d+ 后用它启动：py -%d src\\app.py" % (MIN_PY[0], MIN_PY[1], MIN_PY[1]))
    # 32 位解释器容易在装 Pillow 时踩坑，顺带记一下
    if platform.architecture()[0] == "32bit":
        add(WARN, "解释器位数", "32 位（内存上限约 2GB）",
            "媒体类功能建议换 64 位 Python")


def check_stdio():
    """控制台能否输出中文。Windows 英文/日文系统默认 cp437/cp932，会直接崩。"""
    enc = (sys.stdout.encoding or "").lower()
    try:
        "中文测试 · ✓".encode(sys.stdout.encoding or "ascii")
        add(OK, "控制台编码", "%s，可输出中文" % (enc or "?"))
    except Exception:
        add(FAIL, "控制台编码", "%s 无法表示中文" % (enc or "?"),
            "启动前设 set PYTHONIOENCODING=utf-8，或用 start.bat（内部已强制 UTF-8）")


def check_timezone():
    off = -(time.altzone if time.daylight and time.localtime().tm_isdst else time.timezone)
    hours = off / 3600.0
    name = time.tzname[0] if time.tzname else "?"
    msg = "UTC%+.1f（%s）" % (hours, name)
    if abs(hours - 8.0) < 0.01:
        add(OK, "系统时区", msg)
    else:
        add(WARN, "系统时区", msg + " —— 与项目默认的东八区不同",
            "「昨日总结」按本机时区划分自然日，非东八区会整体错位；"
            "如需保持口径一致，把系统时区改成 UTC+8")


def check_dirs(data_dir):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for label, path in (("程序目录", root), ("数据目录", data_dir)):
        if not os.path.isdir(path):
            try:
                os.makedirs(path)
                created = "（已创建）"
            except Exception as exc:
                add(FAIL, label + "可写", "无法创建 %s：%s" % (path, exc),
                    "换个有写权限的位置，或设 NEWS_DATA_DIR 指向可写目录")
                continue
        else:
            created = ""
        if not os.access(path, os.W_OK):
            add(FAIL, label + "可写", "%s 不可写" % path,
                "不要放在 Program Files / 只读挂载点；或设 NEWS_DATA_DIR")
            continue
        # 实际写一次，os.access 在 Windows 上会误报
        try:
            fd, tmp = tempfile.mkstemp(prefix=".wtest-", dir=path)
            os.close(fd)
            try:
                os.unlink(tmp)
            except Exception:
                add(WARN, label + "可写", "可写，但临时文件删不掉：%s" % os.path.basename(tmp),
                    "手动删掉它即可（不影响运行）")
                continue
            add(OK, label + "可写", path + created)
        except Exception as exc:
            add(FAIL, label + "可写", "%s 写入失败：%s" % (path, exc),
                "检查目录权限 / 杀毒软件拦截")


def _ver_tuple(s):
    """'3.53.1' → (3, 53, 1)。不能用 sqlite3.version_info：那是 pysqlite 模块版本，
    3.12 起已弃用，拿它跟 SQLite 版本比会得出完全错误的结论。"""
    out = []
    for part in str(s or "").split("."):
        num = ""
        for ch in part:
            if ch.isdigit():
                num += ch
            else:
                break
        out.append(int(num) if num else 0)
    while len(out) < 3:
        out.append(0)
    return tuple(out[:3])


def check_sqlite(data_dir):
    v = sqlite3.sqlite_version
    if _ver_tuple(v) >= (3, 24):
        add(OK, "SQLite", v + "（支持 UPSERT）")
    else:
        add(FAIL, "SQLite", v + " 过老，不支持 ON CONFLICT",
            "升级 Python（SQLite 随解释器打包）")
    # 真建一个库，验证磁盘与权限
    probe = os.path.join(tempfile.gettempdir(), "nn_env_probe_%d.db" % os.getpid())
    try:
        conn = sqlite3.connect(probe)
        conn.execute("CREATE TABLE t(a INTEGER PRIMARY KEY, b TEXT)")
        conn.execute("INSERT INTO t VALUES(1,'中文') ON CONFLICT(a) DO UPDATE SET b='x'")
        conn.commit()
        conn.close()
        add(OK, "数据库读写", "建表 / 中文 / UPSERT 均正常")
    except Exception as exc:
        add(FAIL, "数据库读写", str(exc), "检查磁盘空间与 Python 安装是否完整")
    finally:
        try:
            os.unlink(probe)
        except Exception:
            pass


def check_port(host, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        add(OK, "端口 %d" % port, "%s 可用" % host)
    except OSError as exc:
        add(WARN, "端口 %d" % port, "被占用或无权限：%s" % exc,
            "换端口：python src\\app.py --port %d" % (port + 1))
    finally:
        s.close()
    # 同时提示一下这个端口的另一个实例在不在跑
    try:
        with socket.create_connection((host, port), timeout=1.0):
            add(WARN, "存量实例", "%s:%d 已有服务在响应" % (host, port),
                "若只是要新增实例，忽略；要重启则先关掉旧的")
    except Exception:
        pass


def check_pillow():
    try:
        from PIL import Image            # noqa: F401
        import PIL
        add(OK, "Pillow（可选）", "已安装 " + getattr(PIL, "__version__", "?"))
    except Exception:
        add(WARN, "Pillow（可选）", "未安装 —— 服务仍可运行，但图片不做服务端缩图",
            "功能机上大概率显示成单色块；需要时 pip install -i "
            "https://mirrors.aliyun.com/pypi/simple/ pillow")


def check_config(data_dir):
    """配置文件的两种情况：已存在（检查能否解析）／不存在（首次运行会自动生成）。"""
    cfg = os.path.join(data_dir, "config.json")
    ex = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "config.example.json")
    if os.path.isfile(cfg):
        try:
            with open(cfg, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            n = len(d.get("sources") or [])
            add(OK, "配置文件", "%s（%d 个源）" % (os.path.basename(cfg), n))
            if not n:
                add(WARN, "新闻源", "配置里 sources 为空，页面会一条新闻都没有",
                    "从 config.example.json 复制完整的 sources 列表")
            # 配置键名是 access_code（正常拼写），src/app.py 读的就是它。
            # 历史版本用过 access_code，老配置里可能还留着，所以下面的
            # 误写列表把它一并挑出来。注意：列表里只能放「错误写法」，
            # 绝不能混进正确键名 —— 否则用户设了口令，自检反而报「字段名
            # 写错」，把正确配置劝成错误配置。
            code = (d.get("access_code") or "").strip()
            wrong = [k for k in ("access_tirw", "access_pwd", "password", "passcode")
                     if (d.get(k) or "").strip()]
            if wrong:
                add(FAIL, "访问口令", "字段名写错了：%s —— 程序只读 access_code，口令不会生效"
                    % "、".join(wrong),
                    "把值改到 access_code 上（这是历史拼写，不是笔误），再重启服务")
            elif code:
                add(OK, "访问口令", "已启用（%d 位）" % len(code))
            else:
                add(WARN, "访问口令", "access_code 为空 —— 谁能访问地址谁就能看",
                    "公网暴露前在 data/config.json 里设一个 4~6 位口令")
        except Exception as exc:
            add(FAIL, "配置文件", "解析失败：%s" % exc,
                "用 UTF-8 保存，或删掉它让程序重新生成（会丢自定义源）")
        return
    if os.path.isfile(ex):
        try:
            with open(ex, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            add(OK, "配置文件", "尚未生成，首次启动会自动从 config.example.json 复制"
                "（%d 个源）" % len(d.get("sources") or []))
        except Exception as exc:
            add(FAIL, "配置文件", "config.example.json 读不了：%s" % exc, "重新解压发布包")
    else:
        add(FAIL, "配置文件", "既没有 data/config.json 也没有 config.example.json",
            "重新解压发布包，别只复制 src 目录")


def check_net(port):
    """可选：直连与代理各测一次，判断是「网络不通」还是「必须走代理」。"""
    import urllib.request
    targets = [("https://www.bing.com/", "国际"), ("https://www.baidu.com/", "国内")]
    opened = []
    for url, label in targets:
        py = urllib.request.ProxyHandler({})          # 显式禁用系统代理
        try:
            req = urllib.request.Request(url, method="HEAD",
                                         headers={"User-Agent": "news-nokia-check"})
            urllib.request.build_opener(py).open(req, timeout=8)
            opened.append(label)
            add(OK, "出网（直连 " + label + "）", url)
        except Exception as exc:
            add(WARN, "出网（直连 " + label + "）", "%s → %s" % (url, type(exc).__name__),
                "若本机必须走代理，在 data/config.json 填 proxy（如 http://127.0.0.1:7890）")
    if not opened:
        add(FAIL, "出网", "两个目标都连不上，抓不到任何新闻",
            "确认这台机器能上网；公司/校园网通常要在 config.json 配 proxy")


def check_files(root):
    need = ["src/app.py", "src/store.py", "src/render.py", "src/extract.py",
            "config.example.json"]
    miss = [p for p in need if not os.path.isfile(os.path.join(root, p))]
    if miss:
        add(FAIL, "文件完整性", "缺少：" + "、".join(miss),
            "不要只拷贝部分文件，整目录复制或重新解压")
    else:
        add(OK, "文件完整性", "%d 个关键文件齐全" % len(need))


# ---------------------------------------------------------------- 输出

def render(title):
    w = max([len(r[1]) for r in ROWS] + [10])
    line = "=" * 62
    print(line)
    print("  " + title)
    print(line)
    for level, item, msg, fix in ROWS:
        print("[%-4s] %s  %s" % (level, item.ljust(w), msg))
        if fix and level != OK:
            print(" " * 9 + "→ " + fix)
    print(line)
    bad = sum(1 for r in ROWS if r[0] == FAIL)
    warn = sum(1 for r in ROWS if r[0] == WARN)
    if bad:
        print("结论：%d 项必须修复，%d 项建议处理。修完再启动服务。" % (bad, warn))
    elif warn:
        print("结论：可以启动，但有 %d 项建议处理。" % warn)
    else:
        print("结论：环境正常，可以直接启动。")
    print("启动命令： python src/app.py --host 127.0.0.1 --port 8300")
    print(line)
    return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser(description="news-nokia 运行环境自检")
    ap.add_argument("--port", type=int, default=8300, help="检查该端口是否可用（默认 8300）")
    ap.add_argument("--net", action="store_true", help="额外测出网连通性（约 10 秒）")
    ap.add_argument("--data-dir", default="", help="数据目录，默认 <项目>/data 或 NEWS_DATA_DIR")
    args = ap.parse_args()

    # 先把控制台切到 UTF-8：否则下面第一句中文就可能崩在这里
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")   # 3.7+
        except Exception:
            pass

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    data_dir = args.data_dir or os.environ.get("NEWS_DATA_DIR") or os.path.join(root, "data")

    check_python()
    check_stdio()
    check_timezone()
    check_files(root)
    check_dirs(data_dir)
    check_sqlite(data_dir)
    check_config(data_dir)
    check_port("127.0.0.1", args.port)
    check_pillow()
    if args.net:
        check_net(args.port)

    print("")
    print("检测环境：%s %s / %s" % (platform.system(), platform.release(), platform.machine()))
    return render("news-nokia 环境自检")


if __name__ == "__main__":
    sys.exit(main())
