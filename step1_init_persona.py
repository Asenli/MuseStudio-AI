"""
第一步：为指定锚点组生成 4 张固定基础锚点图（正脸 + 左侧脸 + 右侧脸 + 全身身材）。

支持多锚点组（--group）：
- 会自动读取 assets/anchor_groups/<group_id>/group.json 中每张图对应的固定风格提示词（anchor_prompts）
  与人设配置（persona），依次生成并锁定 4 张基础锚点图。

用法：
- 为当前默认锚点组生成 4 张基础锚点图：
  python step1_init_persona.py --force

- 为指定锚点组生成（例如御姐 175cm/100斤组）：
  python step1_init_persona.py --group yujie_175_50kg --force
"""

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv

from src.anchor_groups import (
    ANCHOR_FILENAMES,
    build_default_anchor_prompts,
    get_active_group_id,
    get_group,
    get_group_dir,
)
from src.ark_client import ArkClient
from src.image_postprocess import process_for_xiaolvshu

BASE_DIR = Path(__file__).resolve().parent


def resolve_seed_paths(single_path: str, multi_paths: List[str]) -> List[Path]:
    raw = list(multi_paths)
    if single_path:
        raw.insert(0, single_path)

    resolved: List[Path] = []
    for item in raw:
        p = Path(item)
        if not p.is_absolute():
            p = BASE_DIR / p
        if not p.exists():
            raise FileNotFoundError(f"找不到指定的种子参考图: {p}")
        if p not in resolved:
            resolved.append(p)
    return resolved


def init_group_anchors(
    group_id: str,
    seed_images: List[Path] | None = None,
    force: bool = False,
    image_model: str = "",
    user_id: Optional[int] = None,
    enforce_balance: bool = False,
    log_fn=print,
) -> Path:
    grp = get_group(group_id)
    gdir = get_group_dir(grp["group_id"])
    gdir.mkdir(parents=True, exist_ok=True)

    front_path = gdir / "01_face_front.jpg"
    left_path = gdir / "02_face_left45.jpg"
    right_path = gdir / "03_face_right45.jpg"
    body_path = gdir / "04_body_full.jpg"
    target_paths = (front_path, left_path, right_path, body_path)

    if not force and all(p.exists() for p in target_paths):
        log_fn(f"✅ 锚点组 [{grp['display_name']}] 已存在完整的 4 张基础锚点图：")
        for p in target_paths:
            log_fn(f"   - {p}")
        log_fn("如需重新生成，请加上 --force 参数。")
        return gdir

    persona = grp.get("persona", {})
    anchor_prompts = grp.get("anchor_prompts") or build_default_anchor_prompts(persona)
    anchor_run_id = f"anchor_{grp['group_id']}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    client = ArkClient(
        image_model=image_model.strip() or None,
        run_id=anchor_run_id,
        anchor_group=grp["group_id"],
        user_id=user_id,
        enforce_balance=enforce_balance,
    )
    log_fn(f"🤖 生图模型: {client.image_model}")

    explicit_seeds = seed_images or []
    front_refs: List[Path] = []
    if explicit_seeds:
        front_refs = explicit_seeds
    elif grp.get("use_seeds_for_front") and grp.get("seed_images"):
        front_refs = resolve_seed_paths("", grp["seed_images"])

    if front_refs:
        log_fn(f"📌 [{grp['group_id']}] 正脸将参考种子图: {[p.name for p in front_refs]}")
    else:
        log_fn(f"📌 [{grp['group_id']}] 正脸将严格按固定风格提示词生成（不带遮挡/眼镜干扰）")

    # 1. 正脸基准
    log_fn("\n[1/4] 正在生成【正脸基础锚点】01_face_front.jpg ...")
    front_prompt = anchor_prompts["01_face_front.jpg"]
    front_bytes = client.generate_image(prompt=front_prompt, reference_images=front_refs, action="init_anchor")
    process_for_xiaolvshu(front_bytes, front_path, add_subtle_grain=True)
    log_fn(f"   ✅ 已保存: {front_path}")

    # 2. 侧脸 A 基准（锁定正脸）
    log_fn("\n[2/4] 正在生成【侧脸 A 基础锚点】02_face_left45.jpg ...")
    left_refs = [front_path] + (front_refs[:2] if front_refs else [])
    left_prompt = anchor_prompts["02_face_left45.jpg"]
    left_bytes = client.generate_image(prompt=left_prompt, reference_images=left_refs, action="init_anchor")
    process_for_xiaolvshu(left_bytes, left_path, add_subtle_grain=True)
    log_fn(f"   ✅ 已保存: {left_path}")

    # 3. 侧脸 B 基准（锁定正脸+侧脸A）
    log_fn("\n[3/4] 正在生成【侧脸 B 基础锚点】03_face_right45.jpg ...")
    right_refs = [front_path, left_path] + (front_refs[:1] if front_refs else [])
    right_prompt = anchor_prompts["03_face_right45.jpg"]
    right_bytes = client.generate_image(prompt=right_prompt, reference_images=right_refs, action="init_anchor")
    process_for_xiaolvshu(right_bytes, right_path, add_subtle_grain=True)
    log_fn(f"   ✅ 已保存: {right_path}")

    # 4. 全身身材基准（锁定前3张脸部多角度）
    log_fn("\n[4/4] 正在生成【全身身材基础锚点】04_body_full.jpg ...")
    body_refs = [front_path, left_path, right_path]
    body_prompt = anchor_prompts["04_body_full.jpg"]
    body_bytes = client.generate_image(prompt=body_prompt, reference_images=body_refs, action="init_anchor")
    process_for_xiaolvshu(body_bytes, body_path, add_subtle_grain=True)
    log_fn(f"   ✅ 已保存: {body_path}")

    manifest = {
        "group_id": grp["group_id"],
        "display_name": grp["display_name"],
        "persona_name": persona.get("name", ""),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "anchors": {name: str((gdir / name).relative_to(BASE_DIR)).replace("\\", "/") for name in ANCHOR_FILENAMES},
    }
    (gdir / "anchor_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    u = client.session_usage
    log_fn(f"\n🎉 锚点组 [{grp['display_name']}] 4 张基础锚点图生成完成！")
    log_fn(f"📊 本次消耗：生图 {u['images_generated']} 张 | 参考估算 ¥{u['estimated_cost_cny']}")
    log_fn(f"📁 保存目录：{gdir}")
    return gdir


def main() -> None:
    load_dotenv(BASE_DIR / ".env")

    parser = argparse.ArgumentParser(description="为指定锚点组初始化正脸、双侧脸与全身身材 4 张基础锚点图")
    parser.add_argument("--group", type=str, default="", help="目标锚点组 ID（默认使用当前激活组）")
    parser.add_argument("--image-model", type=str, default="", help="可选：临时切换生图模型 ID")
    parser.add_argument("--seed-image", type=str, default="", help="可选：单张初始参考图路径")
    parser.add_argument("--seed-images", nargs="+", default=[], help="可选：多张初始参考图路径")
    parser.add_argument("--force", action="store_true", help="强制重新生成并覆盖现有锚点基准图")
    args = parser.parse_args()

    gid = args.group.strip() or get_active_group_id()
    seed_refs = resolve_seed_paths(args.seed_image, args.seed_images)
    init_group_anchors(group_id=gid, seed_images=seed_refs, force=args.force, image_model=args.image_model)


if __name__ == "__main__":
    main()
