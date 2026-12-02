import io
import random
from pathlib import Path
from PIL import Image, ImageOps


def trim_black_letterbox(
    input_path: str | Path,
    output_path: str | Path,
    dark_threshold: int = 28,
) -> Path:
    """
    自动裁掉手机相册截图上下/左右的纯黑留白边及角落小图标，保留中间真实照片区域。
    如果原图本身没有黑边，则按高质量原样保存。
    """
    src = Path(input_path)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    with Image.open(src) as raw_img:
        img = raw_img.convert("RGB")
        w, h = img.size
        gray = img.convert("L")
        px = gray.load()

        # 扫描每一行：非黑像素比例 > 50% 视为正文照片区域（跳过黑边上的白色 "X" / "7/8" 小字）
        row_active = []
        for y in range(h):
            lit = sum(1 for x in range(0, w, max(1, w // 120)) if px[x, y] > dark_threshold)
            sampled = len(range(0, w, max(1, w // 120)))
            row_active.append(lit > sampled * 0.45)

        top = 0
        while top < h and not row_active[top]:
            top += 1
        bottom = h - 1
        while bottom > top and not row_active[bottom]:
            bottom -= 1

        # 扫描左右黑边
        col_active = []
        y_step = max(1, (bottom - top + 1) // 120)
        for x in range(w):
            lit = sum(1 for y in range(top, bottom + 1, y_step) if px[x, y] > dark_threshold)
            sampled = len(range(top, bottom + 1, y_step))
            col_active.append(lit > sampled * 0.45)

        left = 0
        while left < w and not col_active[left]:
            left += 1
        right = w - 1
        while right > left and not col_active[right]:
            right -= 1

        crop_w = right - left + 1
        crop_h = bottom - top + 1
        if crop_w >= w * 0.40 and crop_h >= h * 0.40:
            img = img.crop((left, top, right + 1, bottom + 1))

        img.save(out, format="JPEG", quality=95, optimize=True)
    return out


def process_for_xiaolvshu(
    raw_image_bytes: bytes,
    output_path: str | Path,
    target_width: int = 1080,
    target_height: int = 1440,
    add_subtle_grain: bool = True,
) -> Path:
    """
    将生成图后处理为微信公众号小绿书最优格式：
    1. 居中无变形裁切为 3:4 竖图 (1080x1440)
    2. 叠加极轻微的手机自然颗粒感（去 AI 塑料感）
    3. 重新保存 JPEG，自动清除 AI 生成元数据
    """
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    img = Image.open(io.BytesIO(raw_image_bytes)).convert("RGB")
    img = ImageOps.fit(img, (target_width, target_height), method=Image.Resampling.LANCZOS)

    if add_subtle_grain:
        # 轻量级局部像素微噪点（避免依赖 numpy，纯 Pillow 快速处理）
        grain_w, grain_h = target_width // 2, target_height // 2
        noise = Image.new("RGB", (grain_w, grain_h))
        pixels = [
            (
                random.randint(122, 134),
                random.randint(122, 134),
                random.randint(122, 134),
            )
            for _ in range(grain_w * grain_h)
        ]
        noise.putdata(pixels)
        noise = noise.resize((target_width, target_height), Image.Resampling.BILINEAR)
        img = Image.blend(img, noise, alpha=0.025)

    img.save(out, format="JPEG", quality=92, optimize=True)
    return out
