"""把已有的图片缓存批量重缩到功能机尺寸。

用法
----
    python tools/rescale_images.py              # 预览（不写盘）
    python tools/rescale_images.py --yes        # 真的执行
    python tools/rescale_images.py --yes -v     # 逐条打印

为什么需要它
------------
`/i/<name>` 是「首次请求时缩、缩完覆盖」的惰性策略：用户没点到的图不会缩。
改尺寸或第一次上线缩图功能时，缓存里已经存着一批大图 —— 它们下次被请求时会
自动缩，但如果想立刻降磁盘占用（或验证整体效果），就需要这个工具一次性处理完。

安全设计
--------
- 默认 **dry-run**，必须显式 `--yes` 才写盘
- 缩完写临时文件再 `os.replace` 覆盖，中途失败不会留下半截文件
- 缩不动（格式不支持/解码失败/反而更大）就原样保留并计数，绝不删图
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import app              # noqa: E402
import imgproc          # noqa: E402
from store import Store  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="批量把图片缓存缩到手机尺寸")
    ap.add_argument("--yes", action="store_true", help="真的写盘（默认只预览）")
    ap.add_argument("--width", type=int, default=0, help="覆盖配置里的目标宽度")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    if not imgproc.HAVE_PIL:
        print("未安装 Pillow，无法缩图。先 pip install pillow")
        return 1

    cfg = app.load_config()
    store = Store(app.DB_FILE)
    width = args.width or int(cfg.get("img_max_width") or imgproc.DEFAULT_WIDTH)
    quality = int(cfg.get("img_quality") or imgproc.DEFAULT_QUALITY)
    over = int(cfg.get("img_shrink_over") or imgproc.SHRINK_OVER)

    if not app.IMG_DIR.exists():
        print("图片缓存目录不存在：%s" % app.IMG_DIR)
        return 0

    rows = store.cached_image_paths()
    done = skipped = failed = 0
    before = after = 0
    for name, size in rows:
        path = app.IMG_DIR / name
        if not path.is_file():
            continue
        raw = path.read_bytes()
        before += len(raw)
        # 判断交给 imgproc.shrink：它同时看体积和宽度两个维度。
        # 不能在这里按体积提前跳过 —— 450×300 / 56KB 的缩略图不超体积阈值，
        # 但宽度是目标的两倍，照样该缩（实测 airandspaceforces 就是这种）。
        out, changed = imgproc.shrink(raw, width, quality, over)
        if not changed:
            after += len(raw)
            skipped += 1
            if args.verbose:
                print("  跳过 %-20s %5dKB（够小/够窄/缩不动）" % (name, len(raw) // 1024))
            continue
        after += len(out)
        done += 1
        print("  %-20s %5dKB → %4dKB" % (name, len(raw) // 1024, len(out) // 1024))
        if args.yes:
            tmp = None
            try:
                fd, tmp = tempfile.mkstemp(dir=str(app.IMG_DIR), suffix=".tmp")
                with os.fdopen(fd, "wb") as fh:
                    fh.write(out)
                os.replace(tmp, path)
                store.set_image_meta(name, "image/jpeg", len(out), scaled=1)
            except OSError as exc:
                print("    写盘失败：%s" % exc)
                if tmp and os.path.exists(tmp):
                    os.unlink(tmp)
                failed += 1
                done -= 1

    print()
    print("处理 %d 张：缩图 %d / 跳过 %d / 失败 %d" % (len(rows), done, skipped, failed))
    print("总体积 %.1f MB → %.1f MB（省 %.1f%%）" % (
        before / 1048576.0, after / 1048576.0,
        100.0 * (before - after) / before if before else 0))
    if not args.yes:
        print("以上是预览。确认无误后加 --yes 执行。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
