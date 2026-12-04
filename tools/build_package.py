#!/usr/bin/env python3
"""news-nokia 发布包构建。

产出 dist/news-nokia/ (目录) 与 dist/news-nokia-<日期>.zip。

三条硬规则
1. **包内不含 data/**：那里有 config.json、news.db 与图片缓存。包内只放 config.example.json。
2. **构建后反向扫描整个产物**，确认本机凭据（access_code、带密码的代理）没有被带进去，
   扫描不通过就删掉产物并返回非零。这一步不是多余的 —— 这类错误一旦发出去就收不回。
3. 依赖零第三方包，所以不打包虚拟环境，目标机装 Python 3.10+ 即可跑。

    python tools/build_package.py
    python tools/build_package.py --no-zip
    python tools/build_package.py --out D:/pkg
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_NAME = "news-nokia"

# 直接扫描目录，不写白名单 —— 写过白名单，新增 src/classify.py 时就漏打过，
# 而且包内自测要等解压到干净目录才会暴露，代价很高。
SRC_FILES = sorted("src/" + p.name for p in (ROOT / "src").glob("*.py"))
TOOL_FILES = sorted("tools/" + p.name for p in (ROOT / "tools").glob("*.py"))
ROOT_FILES = ["start.bat", "tunnel.bat", "README.md"]
CONFIG_EXAMPLE = "config.example.json"


def secrets_from_local_config() -> list[str]:
    """从本机 data/config.json 取需要防泄漏的字符串。取不到就返回空表。"""
    path = ROOT / "data" / "config.json"
    out: list[str] = []
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return out
    code = (cfg.get("access_code") or "").strip()
    if len(code) >= 6:
        out.append(code)
    proxy = (cfg.get("proxy") or "").strip()
    if "@" in proxy:
        out.append(proxy)                       # 形如 http://user:pass@host:port
        out.append(proxy.split("@")[0].split("//")[-1])
    # 模型 API Key 同样是凭据。原来只扫口令与代理，`ask.api_key` 漏在外面 ——
    # 一旦哪天它被写进某个默认值或文档示例，扫描也发现不了。
    # 每个带 api_key 的段都要扫。**2026-11-28 踩过**：密钥从 ask 段迁到 summary 段，
    # 这里漏了 summary，结果 config.example.json 把真实 key 原样带进了发布包。
    # 2026-12-04 段名又从 summary 改成 model（总结功能下线），清单同步。
    for k in ("model", "summary", "ask", "translate", "ai_classify"):
        key = ((cfg.get(k) or {}).get("api_key") or "").strip()
        if len(key) >= 8:
            out.append(key)
    return out


def write_example() -> int:
    """从本机 config.json 重新生成 config.example.json（清空所有凭据）。

    为什么需要：示例配置是新机器首次运行时唯一的模板（app.py 发现没有
    data/config.json 就复制它）。它一旦落后，新部署会**静默丢掉所有按源规则**
    （France24 的 Sec-Fetch、MoscowTimes 的 UA、feed_body…），
    表现为「换台机器就只剩第一段」，而且不会有任何报错。
    """
    src = ROOT / "data" / "config.json"
    if not src.is_file():
        print("  [失败] 没有 data/config.json 可作模板")
        return 1
    cfg = json.loads(src.read_text(encoding="utf-8"))
    cfg["access_code"] = ""
    cfg["proxy"] = ""
    # 同上：新增段落时这里必须同步，否则示例配置会带着真实 key 发出去。
    for k in ("model", "summary", "ask", "translate", "ai_classify"):
        if isinstance(cfg.get(k), dict):
            cfg[k]["api_key"] = ""
    # 仅供新机首次生成，端口保持默认
    cfg["port"] = 8300
    dst = ROOT / CONFIG_EXAMPLE
    dst.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("  已写入 %s（%d 个源，凭据已清空）" % (dst.name, len(cfg.get("sources") or [])))
    return 0



def scan_credentials(files: list[Path], secrets: list[str]) -> list[str]:
    hits: list[str] = []
    if not secrets:
        return hits
    for f in files:
        try:
            blob = f.read_bytes().decode("utf-8", "ignore")
        except OSError:
            continue
        for s in secrets:
            if s and s in blob:
                hits.append("%s 含凭据片段（长度 %d）" % (f, len(s)))
    return hits


def collect() -> list[tuple[Path, str]]:
    items: list[tuple[Path, str]] = []
    for rel in SRC_FILES + TOOL_FILES + ROOT_FILES:
        p = ROOT / rel
        if not p.is_file():
            print("  [跳过] 缺失：%s" % rel)
            continue
        items.append((p, rel))
    for p in sorted((ROOT / "docs").glob("*.md")):
        items.append((p, "docs/" + p.name))
    example = ROOT / CONFIG_EXAMPLE
    if example.is_file():
        items.append((example, CONFIG_EXAMPLE))
    return items


def main() -> int:
    ap = argparse.ArgumentParser(description="构建 news-nokia 发布包")
    ap.add_argument("--out", default="", help="输出目录（默认 dist/）")
    ap.add_argument("--no-zip", action="store_true", help="只生成目录，不压缩")
    ap.add_argument("--write-example", action="store_true",
                    help="先从 data/config.json 重新生成 config.example.json（清空凭据）")
    args = ap.parse_args()

    if args.write_example:
        rc = write_example()
        if rc:
            return rc

    out_dir = Path(args.out).resolve() if args.out else (ROOT / "dist")
    out_dir.mkdir(parents=True, exist_ok=True)
    pkg = out_dir / PKG_NAME
    if pkg.exists():
        shutil.rmtree(pkg)
    pkg.mkdir(parents=True)

    items = collect()
    written: list[Path] = []
    for src, rel in items:
        dst = pkg / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        written.append(dst)
    print("  已复制 %d 个文件 → %s" % (len(written), pkg))

    secrets = secrets_from_local_config()
    hits = scan_credentials(written, secrets)
    if hits:
        print("\n  [失败] 产物里发现本机凭据，已删除产物：")
        for h in hits:
            print("    - %s" % h)
        shutil.rmtree(pkg)
        return 2
    print("  凭据扫描：%s" % ("通过（本机未配置口令）" if not secrets
                            else "通过（%d 个敏感串均未出现）" % len(secrets)))

    if not args.no_zip:
        stamp = time.strftime("%Y%m%d")
        zpath = out_dir / ("%s-%s.zip" % (PKG_NAME, stamp))
        if zpath.exists():
            zpath.unlink()
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in written:
                zf.write(f, Path(PKG_NAME) / f.relative_to(pkg))
        print("  已打包 %s（%d KB）" % (zpath.name, zpath.stat().st_size // 1024))

    print("\n  完成。目标机解压后：双击 start.bat，或在命令行 python src/app.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
