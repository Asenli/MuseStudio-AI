"""
多模式人物 / 穿搭 / 场景无痕融合流水线（支持：仅换背景 | 人不变·换穿搭 | 换穿搭+换背景）。

核心能力：
1. `bg_only`（仅换背景）：保留源人物身份、身材比例、姿势与全部穿搭，迁移到目标新背景；
2. `outfit_only`（人不变·换穿搭）：严格锁定源图人物与源图原本场景/光照不变，仅更换目标穿搭图或文字指定服装；
3. `both`（换穿搭+换背景）：同时锁死源图人物与姿态、目标穿搭、目标新场景三要素无痕光影合成。
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from dotenv import load_dotenv

from src.ark_client import ArkClient
from src.database import register_user_run
from src.image_postprocess import process_for_xiaolvshu, trim_black_letterbox

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_ROOT = BASE_DIR / "output"
HISTORY_PATH = BASE_DIR / "data" / "history.json"

SWAP_MODE_LABELS = {
    "bg_only": "仅换背景",
    "outfit_only": "人不变·换穿搭",
    "both": "换穿搭+换背景",
}

SWAP_MODE_PREFIX = {
    "bg_only": "swap_bg_",
    "outfit_only": "swap_outfit_",
    "both": "swap_both_",
}

CLEAN_BG_PROMPT = (
    "基于参考图进行专业级物体擦除修图，生成一张无人空镜室内实拍图。"
    "【必须严格保留】保持参考图完全一致的室内外空间结构、镜框边框与透视角度、柜门/墙面纹路、插座与地板/地面细节，以及原本真实的光照色调。"
    "【必须完全清除】彻底移除画面中的人物、手持手机与穿搭衣物以及其投射在柜门/墙上的影子；"
    "同时彻底清除角落任意文字水印（如小红书水印或ID字样）。"
    "被人物遮挡的背景结构请自然连续补全，保持普通iPhone原相机直出实拍质感，绝无PS修图痕迹、无人入镜。"
)


def _sticker_rule_text(remove_stickers: bool) -> str:
    if not remove_stickers:
        return ""
    return "若图1手机或脸部区域带有卡通兔子/贴纸等遮挡装饰，请彻底去除卡通贴纸，改为手持真实手机自然挡住面部（或清晰自然展现原本神态）；"


def _build_bg_only_prompt(remove_stickers: bool = True, extra_instruction: str = "") -> str:
    extra = f"额外要求：{extra_instruction.strip()}。" if extra_instruction.strip() else ""
    return (
        "专业手机实拍人物与室内外环境无痕重光照融合，禁止抠图感、禁止AI塑料磨皮光泽。\n"
        "【图1来源规则（仅保留人物与穿搭）】：\n"
        "严格保留图1中的同一位女性：完全保留她的身高体型比例、长腿线条、站姿动作、腿部角度、手持手机自拍动作，以及全身原始穿搭、袜子、鞋子、包包。\n"
        f"{_sticker_rule_text(remove_stickers)}"
        "彻底丢弃图1原本的房间/街景旧背景、旧墙面窗帘、镜面多余英文字母（如“inside”）和任何截图黑边。\n\n"
        "【图2来源规则（严格锁定目标环境）】：\n"
        "背景空间必须100%还原图2的环境：严格保持图2的镜框/建筑透视、柜门/墙面/开关插座/地板及原本室内外光线与色温，严禁出现图2原有他人身影或水印。\n\n"
        "【真实融合要求】：\n"
        "将图1人物按合理真实人体高度站在图2地面上，根据图2环境光重新渲染肤色与衣物反光，必须在鞋底与地面接触处生成真实地面接触阴影，"
        "并在背后墙面/柜门投下极轻微漫反射人影；保留普通iPhone原相机手持拍摄的轻微真实颗粒感。\n"
        f"{extra}"
    )


def _build_outfit_only_prompt(
    has_outfit_img: bool,
    outfit_prompt: str = "",
    remove_stickers: bool = True,
    extra_instruction: str = "",
) -> str:
    outfit_desc = f"目标穿搭描述：{outfit_prompt.strip()}。" if outfit_prompt.strip() else ""
    extra = f"额外要求：{extra_instruction.strip()}。" if extra_instruction.strip() else ""
    if has_outfit_img:
        outfit_rule = (
            "【图2来源规则（仅提取穿搭单品）】：\n"
            "提取图2人物所穿的全部服装穿搭（上衣/外套、下装/裙裤、袜子/黑丝、鞋履、配饰/包包），包括版型剪裁、颜色面料与材质纹理；"
            "彻底忽略图2的人脸身份、身高体型与图2原本的背景环境。\n"
            f"{outfit_desc}\n"
        )
    else:
        outfit_rule = f"【目标换装规则】：\n将人物全身服装替换为：{outfit_prompt.strip()}。面料质感、剪裁与鞋履搭配高度写实。\n"

    return (
        "专业级虚拟试穿与真实换装融合，确保人物与原有场景完全不动，禁止AI塑料感。\n"
        "【图1来源规则（严格锁定人物与原有场景）】：\n"
        "100%保留图1中的同一位女性：完全锁定她的五官容貌/遮脸持机动作、发型、身高体型比例（不发胖不变形）、四肢站姿角度；\n"
        "100%保留图1原本所在的拍摄环境、背景物品、镜子/墙面、地板与原本的光照色温方向（仅随新衣服微调衣服上的光影受光面，严禁改变原有房间或街景背景）。\n"
        f"{_sticker_rule_text(remove_stickers)}\n"
        f"{outfit_rule}\n"
        "【自然穿衣融合要求】：\n"
        "让目标穿搭自然贴合图1人物的肩线、腰身曲线、手臂弯折与腿部动态，生成符合图1环境光向的服装褶皱、受光高光与投射阴影，"
        "领口、袖口、腰线及下摆与身体过渡自然真实，保持普通iPhone原相机直出噪点与清晰度。\n"
        f"{extra}"
    )


def _build_both_swap_prompt(
    has_outfit_img: bool,
    outfit_prompt: str = "",
    remove_stickers: bool = True,
    extra_instruction: str = "",
) -> str:
    outfit_desc = f"补充穿搭细节：{outfit_prompt.strip()}。" if outfit_prompt.strip() else ""
    extra = f"额外要求：{extra_instruction.strip()}。" if extra_instruction.strip() else ""
    if has_outfit_img:
        outfit_rule = (
            "【图2来源规则（提取目标穿搭）】：\n"
            "提取图2的全套服装搭配（外套/上衣、裙装/裤装、丝袜、鞋履与包包），准确保留其颜色、版型与面料细节，严禁保留图2原本人物身份与图2旧背景。\n"
            f"{outfit_desc}\n"
        )
        bg_ref_idx = "图3"
    else:
        outfit_rule = f"【目标换装要求】：\n为人物换上全新穿搭：{outfit_prompt.strip()}，彻底替换图1原有的衣服、鞋包。\n"
        bg_ref_idx = "图2"

    return (
        "专业摄影三要素合成（人物身份动作 + 新穿搭 + 新背景），要求画面极度自然和谐，像在目标场景实拍。\n"
        "【图1来源规则（仅保留人物身份、身材与动作）】：\n"
        "严格锁定图1中的同一位女性：保留她的相貌特征（若手持手机自拍则保留手持动作）、发型、苗条修长身材比例与站姿动作；"
        "彻底丢弃图1原本的衣服和原本的背景环境及水印。\n"
        f"{_sticker_rule_text(remove_stickers)}\n"
        f"{outfit_rule}"
        f"【{bg_ref_idx}来源规则（严格锁定目标新背景）】：\n"
        f"背景空间必须100%还原{bg_ref_idx}的室内外环境、空间透视、镜框/墙面/家具/地板与原本光线色调，严禁保留原有人物或角落水印。\n\n"
        "【真实融合要求】：\n"
        f"让穿着目标新穿搭的图1人物以真实合理比例站在{bg_ref_idx}地面上，依据{bg_ref_idx}的环境光源重算皮肤与新衣服的颜色受光、褶皱高光、"
        "鞋底地面接触阴影和墙面柔和漫反射影，保持普通iPhone原相机直出实拍质感，绝无贴图割裂感。\n"
        f"{extra}"
    )


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def run_scene_swap(
    subject_paths: List[Path],
    background_path: Optional[Path] = None,
    outfit_path: Optional[Path] = None,
    outfit_prompt: str = "",
    swap_mode: str = "bg_only",
    extract_clean_bg: bool = True,
    remove_stickers: bool = True,
    extra_instruction: str = "",
    image_model: str = "",
    llm_model: str = "",
    enable_qa: bool = True,
    qa_min_score: int = 7,
    max_retry: int = 1,
    add_grain: bool = True,
    user_id: Optional[int] = None,
    enforce_balance: bool = False,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """执行多模式人物换背景/换穿搭融合流水线，返回结构化结果。"""
    load_dotenv(BASE_DIR / ".env", override=True)
    log = log_fn or print

    mode = (swap_mode or "bg_only").strip()
    if mode not in SWAP_MODE_LABELS:
        raise ValueError(f"不支持的替换模式: {mode}，可选值：{list(SWAP_MODE_LABELS.keys())}")
    if not subject_paths:
        raise ValueError("至少需要提供 1 张源人物原图")
    if mode in {"bg_only", "both"} and (not background_path or not Path(background_path).exists()):
        raise ValueError(f"「{SWAP_MODE_LABELS[mode]}」模式下必须提供有效的目标背景图")
    has_outfit_file = bool(outfit_path and Path(outfit_path).exists())
    if mode in {"outfit_only", "both"} and not has_outfit_file and not outfit_prompt.strip():
        raise ValueError(f"「{SWAP_MODE_LABELS[mode]}」模式下请至少上传穿搭参考图或填写目标穿搭文字描述")

    mode_label = SWAP_MODE_LABELS[mode]
    run_id = SWAP_MODE_PREFIX[mode] + datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out_dir = OUTPUT_ROOT / run_id
    prep_dir = out_dir / "_prep"
    out_dir.mkdir(parents=True, exist_ok=True)
    prep_dir.mkdir(parents=True, exist_ok=True)

    if user_id is not None:
        register_user_run(run_id, user_id)

    client = ArkClient(
        llm_model=llm_model.strip() or None,
        image_model=image_model.strip() or None,
        run_id=run_id,
        anchor_group=f"scene_swap_{mode}",
        user_id=user_id,
        enforce_balance=enforce_balance,
    )

    log(f"\n================ 开始【{mode_label}】融合 ({run_id}) ================")
    log(f"🤖 本次模型: 生图={client.image_model} | 视觉质检={client.llm_model}")
    log(f"📌 待处理人物原图: {len(subject_paths)} 张 | 模式: {mode_label}")

    # 1. 自动裁掉截图黑边
    log("\n[步骤 1/4] 预处理截图黑边与留白...")
    prep_subjects: List[Path] = [
        trim_black_letterbox(sp, prep_dir / f"subj_{i:02d}_trimmed.jpg")
        for i, sp in enumerate(subject_paths, 1)
    ]
    prep_bg: Optional[Path] = (
        trim_black_letterbox(background_path, prep_dir / "bg_trimmed.jpg")
        if (mode in {"bg_only", "both"} and background_path)
        else None
    )
    prep_outfit: Optional[Path] = (
        trim_black_letterbox(outfit_path, prep_dir / "outfit_trimmed.jpg")
        if (mode in {"outfit_only", "both"} and has_outfit_file and outfit_path)
        else None
    )
    log("   ✅ 已完成输入图片黑边自动识别与裁剪")

    # 2. 提取干净环境底图（仅在涉及换背景时执行）
    effective_bg: Optional[Path] = prep_bg
    clean_bg_info: Optional[Dict[str, str]] = None
    if mode in {"bg_only", "both"} and prep_bg is not None:
        if extract_clean_bg:
            log("\n[步骤 2/4] 正在从目标背景提取无人净背景（抹除原人物与角落水印）...")
            clean_bg_path = out_dir / "00_clean_background.jpg"
            clean_bytes = client.generate_image(
                prompt=CLEAN_BG_PROMPT,
                reference_images=[prep_bg],
                size="1728x2304",
                action="extract_clean_bg",
            )
            process_for_xiaolvshu(clean_bytes, clean_bg_path, add_subtle_grain=False)
            effective_bg = clean_bg_path
            clean_bg_info = {
                "name": clean_bg_path.name,
                "url": f"/files/output/{run_id}/{clean_bg_path.name}",
                "path": str(clean_bg_path),
            }
            log(f"   ✅ 干净环境底图已生成: {clean_bg_path.name}")
        else:
            log("\n[步骤 2/4] 直接使用上传的目标背景图作为环境参考...")
    else:
        log("\n[步骤 2/4] 「人不变·换穿搭」模式保持原图背景，跳过环境提取...")

    # 3. 拼装提示词并逐张融合
    log(f"\n[步骤 3/4] 正在按【{mode_label}】模式执行批量融合与光影统一...")
    if mode == "bg_only":
        base_prompt = _build_bg_only_prompt(remove_stickers=remove_stickers, extra_instruction=extra_instruction)
    elif mode == "outfit_only":
        base_prompt = _build_outfit_only_prompt(
            has_outfit_img=(prep_outfit is not None),
            outfit_prompt=outfit_prompt,
            remove_stickers=remove_stickers,
            extra_instruction=extra_instruction,
        )
    else:
        base_prompt = _build_both_swap_prompt(
            has_outfit_img=(prep_outfit is not None),
            outfit_prompt=outfit_prompt,
            remove_stickers=remove_stickers,
            extra_instruction=extra_instruction,
        )

    final_images: List[Path] = []
    qa_reports: List[Dict[str, Any]] = []

    for idx, subj_path in enumerate(prep_subjects, 1):
        log(f"\n   ▶ 正在处理第 {idx}/{len(prep_subjects)} 张 [{subj_path.name}] ...")
        refs: List[Path] = [subj_path]
        if mode in {"outfit_only", "both"} and prep_outfit is not None:
            refs.append(prep_outfit)
        if mode in {"bg_only", "both"} and effective_bg is not None:
            refs.append(effective_bg)

        best_path: Optional[Path] = None
        best_score = -1
        best_qa: Dict[str, Any] = {}
        cur_prompt = base_prompt
        attempts = (max(0, int(max_retry)) + 1) if enable_qa else 1

        for attempt in range(1, attempts + 1):
            temp_path = out_dir / f"tmp_{idx:02d}_try{attempt}.jpg"
            raw_bytes = client.generate_image(
                prompt=cur_prompt,
                reference_images=refs,
                size="1728x2304",
                action=f"swap_{mode}",
            )
            process_for_xiaolvshu(raw_bytes, temp_path, add_subtle_grain=add_grain)

            if not enable_qa:
                best_path = temp_path
                best_qa = {"score": "-", "summary": "已生成（跳过视觉质检）"}
                log("      ✅ 已完成合成")
                break

            qa = client.inspect_scene_swap(
                candidate_path=temp_path,
                subject_path=subj_path,
                background_path=effective_bg,
                outfit_path=prep_outfit,
                outfit_prompt=outfit_prompt,
                swap_mode=mode,
            )
            score = int(qa.get("score", 0))
            realism = int(qa.get("realism_score", 8))
            passed = bool(qa.get("passed", False)) and score >= int(qa_min_score) and realism >= 7

            log(
                f"      第 {attempt} 次质检 -> 总分: {score}/10 | "
                f"人物: {qa.get('subject_score', '-')}/10 | "
                f"穿搭: {qa.get('outfit_score', '-')}/10 | "
                f"背景: {qa.get('background_score', '-')}/10 | "
                f"真实度: {realism}/10 | {qa.get('summary', '')}"
            )

            if score > best_score:
                best_score = score
                best_path = temp_path
                best_qa = qa

            if passed:
                break

            if attempt < attempts:
                issues = "；".join(qa.get("issues", [])) or "人物、穿搭或背景融合细节待优化"
                log(f"      ⚠️ 未达预期（{issues}），正在自动重抽修正 ...")
                cur_prompt = f"{base_prompt}\n特别修正要求：{issues}，务必使光影色温一致、毫无AI痕迹。"

        if best_path is None:
            log(f"      ❌ 第 {idx} 张未生成成功，已跳过。")
            continue

        final_path = out_dir / f"{idx:02d}_swapped.jpg"
        best_path.rename(final_path)
        for leftover in out_dir.glob(f"tmp_{idx:02d}_try*.jpg"):
            leftover.unlink(missing_ok=True)

        final_images.append(final_path)
        qa_reports.append({"file": final_path.name, "role": f"{mode_label} Look {idx:02d}", "qa": best_qa})

    if not final_images:
        raise RuntimeError("本次融合任务没有产出成图")

    # 4. 归档到 post.txt / report.json / history.json
    log("\n[步骤 4/4] 正在归档成图与融合报告...")
    title = f"{mode_label}（{len(final_images)} 张）"
    desc_parts = [p for p in [outfit_prompt.strip(), extra_instruction.strip()] if p]
    outfit_desc = "；".join(desc_parts) or f"模式：{mode_label}"
    caption = f"已完成「{mode_label}」处理，共产出 {len(final_images)} 张自然实拍成图。\n#{mode_label} #ootd实拍"

    post_txt = (
        f"锚点组：\n{mode_label}\n\n"
        f"标题：\n{title}\n\n"
        f"小绿书正文文案：\n{caption}\n\n"
        f"今日锁定穿搭：\n{outfit_desc}\n\n"
        f"成图列表：\n" + "\n".join(f"- {p.name}" for p in final_images) + "\n"
    )
    (out_dir / "post.txt").write_text(post_txt, encoding="utf-8")
    _save_json(
        out_dir / "report.json",
        {
            "user_id": user_id,
            "swap_mode": mode,
            "mode_label": mode_label,
            "anchor_group": f"scene_swap_{mode}",
            "anchor_group_name": mode_label,
            "models": {"image_model": client.image_model, "llm_model": client.llm_model},
            "usage": client.session_usage,
            "clean_background": clean_bg_info,
            "plan": {"title": title, "caption": caption, "outfit": outfit_desc},
            "qa_reports": qa_reports,
        },
    )

    history = _load_json(HISTORY_PATH, [])
    history.append({
        "run_id": run_id,
        "swap_mode": mode,
        "anchor_group": f"scene_swap_{mode}",
        "anchor_group_name": mode_label,
        "title": title,
        "outfit": outfit_desc,
        "usage": client.session_usage,
        "images": [str(p.relative_to(BASE_DIR)).replace("\\", "/") for p in final_images],
    })
    _save_json(HISTORY_PATH, history)

    u = client.session_usage
    log(
        f"\n📊 本次消耗：生图 {u['images_generated']} 张 | 总 Token {u['total_tokens']} | "
        f"费用 ¥{u['estimated_cost_cny']}"
    )
    log(f"🎉 【{mode_label}】全部处理完成！输出目录：{out_dir}")

    return {
        "run_id": run_id,
        "user_id": user_id,
        "balance_after_cny": u.get("balance_after_cny"),
        "swap_mode": mode,
        "mode_label": mode_label,
        "anchor_group": f"scene_swap_{mode}",
        "anchor_group_name": mode_label,
        "models": {"image_model": client.image_model, "llm_model": client.llm_model},
        "usage": client.session_usage,
        "output_dir": str(out_dir),
        "title": title,
        "caption": caption,
        "outfit": outfit_desc,
        "clean_background": clean_bg_info,
        "images": [
            {
                "name": p.name,
                "url": f"/files/output/{run_id}/{p.name}",
                "path": str(p),
            }
            for p in final_images
        ],
        "qa_reports": qa_reports,
    }
