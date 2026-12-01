"""
第零步（可选）：将多张参考人脸融合生成一张全新的【自然妈生感基础人脸模板】。

用法：
1. 默认融合 assets/fusion_inputs/ 下的 3 张人脸图并输出预览到 output/fused_template_preview/：
   python step0_fuse_face.py

2. 手动指定任意 2 张及以上参考图融合：
   python step0_fuse_face.py --images path/to/a.jpg path/to/b.jpg path/to/c.jpg
"""

import argparse
from pathlib import Path
from typing import List

from dotenv import load_dotenv

from src.ark_client import ArkClient
from src.image_postprocess import process_for_xiaolvshu

BASE_DIR = Path(__file__).resolve().parent
FUSION_INPUT_DIR = BASE_DIR / "assets" / "fusion_inputs"
DEFAULT_OUT_DIR = BASE_DIR / "output" / "fused_template_preview"


def resolve_input_images(raw_paths: List[str]) -> List[Path]:
    if raw_paths:
        paths = [Path(p) if Path(p).is_absolute() else (BASE_DIR / p) for p in raw_paths]
    else:
        # 优先把最贴近原相机真实肤质与自然鼻型的 src3 放在首位作为主参考
        preferred = [
            FUSION_INPUT_DIR / "src3_upload2_face.jpg",
            FUSION_INPUT_DIR / "src1_current_face.jpg",
            FUSION_INPUT_DIR / "src2_upload1_face.jpg",
        ]
        if all(p.exists() for p in preferred):
            return preferred
        paths = sorted(FUSION_INPUT_DIR.glob("*.jpg")) + sorted(FUSION_INPUT_DIR.glob("*.png"))

    existing = [p for p in paths if p.exists()]
    if len(existing) < 2:
        raise FileNotFoundError(
            f"至少需要 2 张人脸参考图来进行融合，当前仅找到 {len(existing)} 张。\n"
            f"请将图片放入 {FUSION_INPUT_DIR} 或通过 --images 参数传入。"
        )
    return existing


def main() -> None:
    load_dotenv(BASE_DIR / ".env")

    parser = argparse.ArgumentParser(description="融合多张参考人脸生成全新的自然哑光基础模板")
    parser.add_argument("--images", nargs="+", default=[], help="可选：待融合的多张人脸参考图路径")
    parser.add_argument("--out-dir", type=str, default=str(DEFAULT_OUT_DIR), help="输出预览目录")
    args = parser.parse_args()

    ref_images = resolve_input_images(args.images)
    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = BASE_DIR / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    client = ArkClient()

    print(f"📌 已加载 {len(ref_images)} 张待融合参考图（主真实肤质锚点优先）：{[p.name for p in ref_images]}")

    # 1. 多图融合生成【自然妈生感基础正脸模板】（严格去鼻头高光、去生硬鼻影、哑光真实肤质）
    print("\n[1/2] 正在融合多张参考图生成【自然妈生感基础人脸模板】01_fused_face_template.jpg ...")
    fusion_prompt = (
        "将输入的所有参考图中的女性面部特征自然融合，生成一位全新的23岁真实东亚普通漂亮女生的iPhone原相机实拍正面近景人像。"
        "关键去AI伪影要求（非常重要）：以第一张参考图的真实自然皮肤肌理与妈生柔和鼻型为底色，结合第二张参考图的精致鹅蛋瓜子脸轮廓，"
        "以及第三张参考图的温柔自然杏眼与微笑神态。"
        "必须做到：自然柔和的妈生小鼻头与自然鼻梁过渡，鼻头和鼻梁绝无反光高光亮斑、绝无生硬深色鼻影修容线、绝无网红尖翘整容鼻；"
        "皮肤呈清透柔和的哑光真实肤质，保留极轻微真实毛孔与素颜淡妆气色，绝无重粉色腮红、绝无假白油亮磨皮感。"
        "发型：自然深栗偏黑长直发，带轻微真实碎发与柔和八字碎刘海。"
        "构图与真实生活场景：正脸放松微抿嘴轻笑看向镜头（不露齿大笑），头肩近景，穿着简约奶白色纯棉罗纹短袖T恤；"
        "坐在真实的上海街角咖啡馆靠窗木桌旁，窗外有真实绿树、午后漫射阳光与虚化路人街道，室内环境真实生活化。"
        "iPhone 15 Pro原相机等效50mm人像焦段直出未修生图，自然阴影与轻微真实颗粒，3:4竖屏构图。"
    )
    fused_bytes = client.generate_image(prompt=fusion_prompt, reference_images=ref_images)
    fused_face_path = out_dir / "01_fused_face_template.jpg"
    process_for_xiaolvshu(fused_bytes, fused_face_path, add_subtle_grain=True)
    print(f"   ✅ 已保存自然妈生感基础人脸模板: {fused_face_path}")

    # 2. 基于刚生成的基础人脸模板，出 1 张真实街头抓拍测试图
    print("\n[2/2] 正在基于融合模板生成【真实街景实拍测试】02_fused_lifestyle_preview.jpg ...")
    preview_prompt = (
        "严格保持第一张参考图（融合后基础人脸模板）中的同一位女性的五官长相、自然妈生柔和鼻型、哑光真实肤质与深栗黑长直发完全一致。"
        "绝不添加鼻头亮斑高光、生硬鼻影或重腮红。"
        "真实街拍实景：多云柔和自然光下的上海城市梧桐人行道街边，背景有真实树影、店面与自然虚化路人车辆。"
        "动作与穿搭：等效50mm人像焦段中近景半身抓拍，穿着简约浅灰色修身短袖针织开衫，挎着日常小包，单手自然拨弄耳边碎发，嘴角微抿轻笑看向镜头。"
        "iPhone原相机直出未修生图，自然真实布料褶皱与生活光影，3:4竖屏构图。"
    )
    preview_refs = [fused_face_path, ref_images[0], ref_images[2]]
    preview_bytes = client.generate_image(prompt=preview_prompt, reference_images=preview_refs)
    preview_path = out_dir / "02_fused_lifestyle_preview.jpg"
    process_for_xiaolvshu(preview_bytes, preview_path, add_subtle_grain=True)
    print(f"   ✅ 已保存真实街景预览: {preview_path}")

    print("\n🎉 自然妈生感人脸融合模板生成完成！")
    print(f"请查看预览目录：{out_dir}")
    print("👉 接下来可运行以下命令生成【正脸 + 双侧脸 + 166cm/45kg全身身材】四张基础锚点图：")
    print(f"   python step1_init_persona.py --seed-image {fused_face_path.relative_to(BASE_DIR)} --force")


if __name__ == "__main__":
    main()
