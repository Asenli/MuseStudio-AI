import io
import random
from pathlib import Path
from PIL import Image, ImageOps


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
