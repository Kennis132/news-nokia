"""把插图缩到功能机尺寸再下发。

为什么必须在服务端缩
--------------------
`<img width="220">` 只是告诉 **Opera 转码器**目标宽度，转码器仍然要把**整张原图**
下载完再重压。原图越大，转码器越可能转不完：它会保留图片占位块（尺寸 + 平均色）
但不下发图像数据，手机上就显示成**同尺寸的单色块**。

这不是推测 —— OBML 格式里图片块的定义是：

    'I' chunk: pos, size, fill(图片平均色), file_addr(数据偏移)
    "fill is the image's average color, for use as placeholder
     when images are disabled/loading."

尺寸对、内容是平均色，正说明「占位在、数据没到」。实测同一个首页：
原图 273~406KB 时是色块，缩到 220px 后只剩 12~14KB。

顺带解决流量：功能机按 KB 计费，缩图后单张从 300KB 降到 13KB。

为什么做成可选依赖
------------------
项目其余部分是零第三方依赖。缩图必须有 JPEG 解码器，纯标准库做不到
（不想自己写 Huffman 解码）。所以 Pillow 存在就缩、不存在就原样返回 ——
功能不因此崩溃，只是回到「可能显示色块」的旧行为。
"""

from __future__ import annotations

import io

try:                                    # 可选依赖
    from PIL import Image
    HAVE_PIL = True
except Exception:                       # noqa: BLE001
    Image = None                        # type: ignore[assignment]
    HAVE_PIL = False

# 目标宽度与 `<img width="220">` 保持一致。功能机 240px 屏、DPR=1，
# 220 CSS px 就是 220 物理像素，缩到 220 不会糊。
DEFAULT_WIDTH = 220
# 85 而不是 80：实测 220px 下 q85 只比 q80 多 2~3KB/张（14~16KB），
# PSNR 高 0.3~0.4dB；q90 再多 4KB 收益就明显递减了。
DEFAULT_QUALITY = 85
# 低于这个体积且不超宽就不动它：小图本来就能正常显示，重压只是白白损失画质。
SHRINK_OVER = 60 * 1024
# 宽度超过「目标宽 × 这个系数」才缩。
# 为什么要系数而不是「大于目标就缩」：240px 的图缩到 220px 收益 < 10%，
# 却要承受一次有损重压，不划算。1.2 倍（264px）以上才有明显收益。
WIDTH_SLACK = 1.2

# 只缩这几种能被 Pillow 稳定重编码的格式。GIF 不缩 —— 动图缩完会变成单帧静止图，
# 用户会以为图坏了（记忆里 qq-nokia 已经踩过一次「动图只取首帧」的坑）。
SUPPORTED = {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/bmp"}


def _flatten(im) -> object:
    """透明背景铺白底。

    功能机屏幕没有 alpha 通道，直接转 RGB 时 Pillow 会把透明区填成黑色 ——
    白底 PNG 的图标类图片会变成黑块。gallery-nokia 里已经踩过这个坑。
    """
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        return bg
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def shrink(raw: bytes, width: int = DEFAULT_WIDTH,
           quality: int = DEFAULT_QUALITY,
           over: int = SHRINK_OVER) -> tuple[bytes, bool]:
    """把图片缩到 width 宽。返回 (数据, 是否真的改动了)。

    **两个独立的缩图理由**，任一成立就动手：

    - **体积超阈值**（`over`，默认 60KB）：大图会让 Opera 转码器转不完，
      只保留占位块不下发数据 → 手机上显示成同尺寸色块。
    - **宽度超目标**（`width × WIDTH_SLACK`）：即使体积不大，450px 宽的图
      在 220px 屏上也是白下 2 倍流量。实测 airandspaceforces 的 450×300
      缩略图只有 56KB，按纯体积阈值会被漏掉。

    任何一步失败都退回原数据 —— 缩图是优化，不该让原本能显示的图变成取不到。
    """
    if not HAVE_PIL or not raw:
        return raw, False
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except Exception:                   # noqa: BLE001
        return raw, False
    try:
        ow, oh = im.size
        if ow <= 0 or oh <= 0:
            return raw, False
        too_wide = ow > width * WIDTH_SLACK
        too_heavy = len(raw) > over
        if not too_wide and not too_heavy:
            return raw, False
        im = _flatten(im)
        if ow > width:
            nh = max(1, round(oh * width / ow))
            im = im.resize((width, nh), Image.LANCZOS)
        buf = io.BytesIO()
        # 统一存 JPEG：功能机对 JPEG 支持最好，体积也最小。
        im.save(buf, "JPEG", quality=quality, optimize=True,
                progressive=False)      # 渐进式 JPEG 在旧客户端上兼容性差
        out = buf.getvalue()
        # 重编码反而更大（极少数已高度压缩的原图），那就别换
        if len(out) >= len(raw):
            return raw, False
        return out, True
    except Exception:                   # noqa: BLE001
        return raw, False
