"""
第二步：微信公众号「固定人设小绿书」每日全自动生成与发布主流程。

支持多锚点组（--group）：
- 可随时切换不同的人设锚点组（例如：御姐175cm/100斤组 vs 备份温柔日常166cm/45kg组）；
- 生成时自动加载对应锚点组的 4 张固定基础图（正脸 + 双侧脸 + 全身）及该组固定人设提示词。

用法：
- 使用当前默认锚点组自动策划生成：  python step2_run_daily.py
- 指定锚点组生成：                  python step2_run_daily.py --group yujie_175_50kg
- 指定穿搭主题：                    python step2_run_daily.py --group yujie_175_50kg --theme "黑色短款皮衣配包臀裙"
- 原提示词直出（不改写）：           python step2_run_daily.py --group yujie_175_50kg --raw-prompt "你的完整提示词" --count 2
- 开启每天定时自动跑：               python step2_run_daily.py --schedule 09:30
"""

import argparse
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import schedule
from dotenv import load_dotenv

from src.anchor_groups import get_active_group_id, get_group, get_group_anchor_images
from src.ark_client import ArkClient
from src.database import register_user_run
from src.image_postprocess import process_for_xiaolvshu
from src.publisher import WeChatDraftPublisher, notify_feishu

BASE_DIR = Path(__file__).resolve().parent
HISTORY_PATH = BASE_DIR / "data" / "history.json"
OUTPUT_ROOT = BASE_DIR / "output"


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def plan_daily_post(
    client: ArkClient,
    persona: Dict[str, Any],
    anchor_prompts: Dict[str, str],
    history: List[Dict[str, Any]],
    image_count: int,
    custom_theme: str = "",
) -> Dict[str, Any]:
    """让大模型根据选定锚点组的人设、固定风格提示词与穿搭池策划今日图文。"""
    recent_outfits = [item.get("outfit", "") for item in history[-5:]]
    anchors = persona.get("identity_anchors", {})
    scene_anchor = anchors.get("scene_anchor") or anchors.get("room_anchor", "")
    templates = list(persona.get("shot_templates", []))
    while len(templates) < image_count:
        extra_idx = len(templates) + 1
        templates.append({
            "role": f"图{extra_idx}-氛围延伸抓拍",
            "pose": "在同一穿搭与生活场景下自然变换肢体动作与角度（不戴眼镜、不遮挡五官），保持iPhone原相机实拍质感",
        })
    templates = templates[:image_count]

    system_prompt = (
        "你是顶级的微信公众号小绿书（图片消息）穿搭博主运营总监兼摄影导演。"
        "你必须100%严格遵守所选人设锚点组的脸部、身高体重身材、气质（例如是否戴眼镜等禁忌）以及场景风格，"
        "确保同一篇内容里的所有人物照片穿搭完全统一、脸部与身材完全锁定同一位固定人物，且画面质感真实自然、绝无AI塑料磨皮感。"
        "只输出合法 JSON，不要输出任何额外解释。"
    )

    user_prompt = f"""
请为博主「{persona.get('name', '博主')}」（{persona.get('city', '上海')}，{persona.get('age', 25)}岁，{persona.get('vibe', '')}）策划今天的一篇微信公众号小绿书图片消息。

【固定身份与身材锁定（每张人物图都必须严格遵守）】
- 脸部锚点：{anchors.get('face_anchor', '')}
- 身材锚点：{anchors.get('body_anchor', '')}
- 场景锚点：{scene_anchor}
- 摄影质感：{anchors.get('photography_style', '')}

【4张基础锚点图各自对应的风格总结】
{json.dumps(anchor_prompts, ensure_ascii=False, indent=2)}

【可选穿搭池】
{json.dumps(persona.get('outfit_pool', []), ensure_ascii=False)}

【最近5天已穿过的穿搭（今天禁止重复）】
{json.dumps(recent_outfits, ensure_ascii=False)}

【用户指定主题（如为空请从穿搭池挑选一套未撞衫的今日OOTD）】
{custom_theme or "无，请从穿搭池挑选一套未撞衫的今日OOTD"}

【文案风格要求】
{persona.get('caption_style', '')}

【需要生成的 {len(templates)} 张分镜结构】
{json.dumps(templates, ensure_ascii=False)}

请严格返回以下 JSON 格式：
{{
  "title": "极简有网感的小绿书标题（6~18字，可带1~2个Emoji）",
  "caption": "2~3行符合人设气质的短文案 + 3个相关话题标签",
  "outfit": "今天锁定的完整穿搭描述（精确到颜色、面料、上衣、下装、袜子、鞋子与配饰，整组图严格统一）",
  "shots": [
    {{
      "index": 1,
      "role": "分镜角色名",
      "is_empty_scene": false,
      "prompt": "完整的中文高质量写实生图提示词。人物图必须开头强调：严格保持4张参考图（正脸、双侧脸、全身身材照）中同一位女性的五官长相、气质（以及是否戴眼镜等固定要求，若人设要求不戴眼镜则必须写明不戴眼镜、裸眼清晰）和完全一致的身高体重身材比例；明确写出今天的统一穿搭、具体自然动作、真实生活化实景与iPhone原相机直出质感。空镜图则设 is_empty_scene 为 true，不要出现人物。"
    }}
  ]
}}
"""
    return client.chat_json(system_prompt=system_prompt, user_prompt=user_prompt, temperature=0.75)


def build_raw_plan(raw_prompt: str, persona: Dict[str, Any], image_count: int) -> Dict[str, Any]:
    """原提示词直出模式：保留用户提示词主体，附加选中锚点组的固定脸部与身材锁定语句。"""
    anchors = persona.get("identity_anchors", {})
    face_anchor = anchors.get("face_anchor", "")
    body_anchor = anchors.get("body_anchor", "")
    shots = []
    for i in range(1, image_count + 1):
        variation = "" if image_count == 1 else f"（第{i}张：在保持同一人物、穿搭和场景的前提下自然微调肢体姿态与机位视角）"
        full_prompt = (
            f"严格保持4张参考图（正脸、双侧脸、全身身材照）中同一位女性的五官长相与气质（{face_anchor}）"
            f"以及身材比例（{body_anchor}）。"
            f"{raw_prompt.strip()} {variation}"
        ).strip()
        shots.append({
            "index": i,
            "role": f"直出图{i}",
            "is_empty_scene": False,
            "prompt": full_prompt,
        })

    short_summary = raw_prompt.strip().splitlines()[0][:24]
    return {
        "title": short_summary or "今日随手拍 📸",
        "caption": f"{short_summary}\n#日常记录 #今日ootd",
        "outfit": raw_prompt.strip(),
        "shots": shots,
    }


def run_once_detailed(
    custom_theme: str = "",
    raw_prompt: str = "",
    anchor_group: str = "",
    image_model: str = "",
    llm_model: str = "",
    image_count: Optional[int] = None,
    enable_qa: bool = True,
    qa_min_score: Optional[int] = None,
    max_retry: Optional[int] = None,
    add_grain: Optional[bool] = None,
    publish_wechat: bool = True,
    user_id: Optional[int] = None,
    enforce_balance: bool = False,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """执行一次完整的生成+质检+归档+发布流程，返回结构化结果字典。"""
    load_dotenv(BASE_DIR / ".env", override=True)
    log = log_fn or print

    group_id = anchor_group.strip() or get_active_group_id()
    group_info = get_group(group_id)
    persona = group_info["persona"]
    anchor_prompts = group_info.get("anchor_prompts", {})
    anchor_images = get_group_anchor_images(group_id)
    history = load_json(HISTORY_PATH, [])

    count = image_count if image_count is not None else int(os.getenv("DAILY_IMAGE_COUNT", "4"))
    count = max(1, min(8, int(count)))
    min_score = qa_min_score if qa_min_score is not None else int(os.getenv("QA_MIN_SCORE", "7"))
    retries = max_retry if max_retry is not None else int(os.getenv("MAX_RETRY_PER_IMAGE", "2"))
    use_grain = add_grain if add_grain is not None else (os.getenv("ADD_SUBTLE_GRAIN", "true").lower() == "true")

    run_id = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out_dir = OUTPUT_ROOT / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    if user_id is not None:
        register_user_run(run_id, user_id)

    client = ArkClient(
        llm_model=llm_model.strip() or None,
        image_model=image_model.strip() or None,
        run_id=run_id,
        anchor_group=group_id,
        user_id=user_id,
        enforce_balance=enforce_balance,
    )

    mode_label = "原提示词直出模式" if raw_prompt.strip() else "AI套图策划模式"
    log(f"\n================ 开始自动创作 ({run_id}) [{mode_label}] ================")
    log(f"🧬 使用锚点组: {group_info['display_name']} ({group_id})")
    log(f"🤖 本次模型: 生图={client.image_model} | 文案/质检={client.llm_model}")
    log(f"📌 已加载该组固定锚点图 ({len(anchor_images)} 张): {[p.name for p in anchor_images]}")

    # 1. 策划今日穿搭与文案 / 或直出计划
    if raw_prompt.strip():
        log("\n[步骤 1/4] 使用原提示词直出模式（跳过大模型改写）...")
        plan = build_raw_plan(raw_prompt=raw_prompt, persona=persona, image_count=count)
    else:
        log("\n[步骤 1/4] 正在策划今日穿搭、文案与分镜 Prompt ...")
        plan = plan_daily_post(
            client=client,
            persona=persona,
            anchor_prompts=anchor_prompts,
            history=history,
            image_count=count,
            custom_theme=custom_theme,
        )

    title = plan["title"]
    caption = plan["caption"]
    outfit = plan["outfit"]
    shots = plan["shots"]
    log(f"   标题: {title}")
    log(f"   穿搭/主题: {outfit}")
    log(f"   分镜数量: {len(shots)} 张")

    # 2. 逐张生图 + 可选视觉模型自动一致性/合规质检
    log("\n[步骤 2/4] 正在按选定锚点组批量生图...")
    final_images: List[Path] = []
    qa_reports: List[Dict[str, Any]] = []

    for shot in shots:
        idx = int(shot.get("index", len(final_images) + 1))
        role = shot.get("role", f"图{idx}")
        is_empty = bool(shot.get("is_empty_scene", False))
        prompt = shot["prompt"]

        log(f"\n   ▶ 正在生成第 {idx}/{len(shots)} 张 [{role}] ...")
        best_path: Path | None = None
        best_score = -1
        best_qa: Dict[str, Any] = {}

        refs = [] if is_empty else anchor_images
        attempts_total = (retries + 1) if enable_qa else 1

        for attempt in range(1, attempts_total + 1):
            temp_path = out_dir / f"tmp_{idx:02d}_try{attempt}.jpg"
            raw_bytes = client.generate_image(prompt=prompt, reference_images=refs)
            process_for_xiaolvshu(raw_bytes, temp_path, add_subtle_grain=use_grain)

            if not enable_qa:
                best_path = temp_path
                best_qa = {"score": "-", "summary": "已跳过自动质检"}
                log("      ✅ 已生成（未开启自动质检）")
                break

            qa = client.inspect_image(
                candidate_path=temp_path,
                anchor_paths=anchor_images,
                expected_outfit=outfit,
                is_empty_scene=is_empty,
            )
            score = int(qa.get("score", 0))
            realism_score = int(qa.get("realism_score", 10))
            wechat_safe = qa.get("wechat_safe", True)
            passed = (
                bool(qa.get("passed", False))
                and score >= min_score
                and realism_score >= 7
                and wechat_safe
            )

            log(
                f"      第 {attempt} 次质检 -> 总分: {score}/10 | "
                f"脸部一致: {qa.get('identity_score', '-')}/10 | "
                f"身材一致: {qa.get('body_score', '-')}/10 | "
                f"真实感: {qa.get('realism_score', '-')}/10 | "
                f"合规: {wechat_safe} | 评语: {qa.get('summary', '')}"
            )

            if score > best_score and wechat_safe:
                best_score = score
                best_path = temp_path
                best_qa = qa

            if passed:
                break

            if attempt < attempts_total:
                issues = "；".join(qa.get("issues", [])) or "人物或细节不够自然"
                log(f"      ⚠️ 未达标（{issues}），正在自动重抽 ...")
                prompt = f"{prompt}。特别修正要求：{issues}，务必保证手指自然、身材比例协调、与参考图高度一致。"

        if best_path is None:
            log(f"      ❌ 第 {idx} 张多次生成均未通过安全合规检查，已自动跳过该张。")
            continue

        final_path = out_dir / f"{idx:02d}_{'scene' if is_empty else 'ootd'}.jpg"
        best_path.rename(final_path)
        for leftover in out_dir.glob(f"tmp_{idx:02d}_try*.jpg"):
            leftover.unlink(missing_ok=True)

        final_images.append(final_path)
        qa_reports.append({"file": final_path.name, "role": role, "qa": best_qa})

    if not final_images:
        raise RuntimeError("本次运行没有产出合格图片，已中止发布。")

    # 3. 保存文案包与历史记录
    log("\n[步骤 3/4] 正在归档成套文案与质检报告 ...")
    post_txt = (
        f"锚点组：\n{group_info['display_name']} ({group_id})\n\n"
        f"标题：\n{title}\n\n"
        f"小绿书正文文案：\n{caption}\n\n"
        f"今日锁定穿搭：\n{outfit}\n\n"
        f"成图列表：\n" + "\n".join(f"- {p.name}" for p in final_images) + "\n"
    )
    (out_dir / "post.txt").write_text(post_txt, encoding="utf-8")
    save_json(
        out_dir / "report.json",
        {
            "user_id": user_id,
            "anchor_group": group_id,
            "anchor_group_name": group_info["display_name"],
            "models": {"image_model": client.image_model, "llm_model": client.llm_model},
            "usage": client.session_usage,
            "plan": plan,
            "qa_reports": qa_reports,
        },
    )

    history.append({
        "run_id": run_id,
        "anchor_group": group_id,
        "anchor_group_name": group_info["display_name"],
        "title": title,
        "outfit": outfit,
        "usage": client.session_usage,
        "images": [str(p.relative_to(BASE_DIR)).replace("\\", "/") for p in final_images],
    })
    save_json(HISTORY_PATH, history)

    # 4. 上传公众号草稿箱（若已配置且开启）+ 飞书通知（若已配置）
    log("\n[步骤 4/4] 正在执行发布与通知 ...")
    draft_id = ""
    wechat = WeChatDraftPublisher()
    if publish_wechat and wechat.is_configured:
        draft_res = wechat.create_newspic_draft(title=title, content=caption, image_paths=final_images)
        draft_id = draft_res.get("media_id", "")
        log(f"   ✅ 已成功存入微信公众号小绿书草稿箱！草稿 media_id = {draft_id}")
    elif not publish_wechat:
        log("   ℹ️ 本次已关闭自动存入公众号草稿箱。")
    else:
        log("   ℹ️ 未在 .env 配置微信公众号 AppID/AppSecret，跳过自动上传，成图已保存在本地目录。")

    feishu_url = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    if feishu_url:
        notify_feishu(feishu_url, title, caption, outfit, out_dir, draft_id=draft_id)
        log("   ✅ 已发送飞书群审核通知。")

    u = client.session_usage
    log(
        f"\n📊 本次用量统计：生图 {u['images_generated']} 张 | "
        f"总 Token {u['total_tokens']} (输入 {u['prompt_tokens']} / 输出 {u['completion_tokens']}) | "
        f"调用 {u['calls']} 次 | 参考估算 ¥{u['estimated_cost_cny']}"
    )
    log(f"🎉 本次流程全部完成！请查看输出目录：{out_dir}")

    return {
        "run_id": run_id,
        "user_id": user_id,
        "balance_after_cny": client.session_usage.get("balance_after_cny"),
        "anchor_group": group_id,
        "anchor_group_name": group_info["display_name"],
        "models": {"image_model": client.image_model, "llm_model": client.llm_model},
        "usage": client.session_usage,
        "output_dir": str(out_dir),
        "title": title,
        "caption": caption,
        "outfit": outfit,
        "draft_id": draft_id,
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


def run_once(custom_theme: str = "", anchor_group: str = "") -> Path:
    result = run_once_detailed(custom_theme=custom_theme, anchor_group=anchor_group)
    return Path(result["output_dir"])


def main() -> None:
    load_dotenv(BASE_DIR / ".env")

    parser = argparse.ArgumentParser(description="微信公众号固定人设小绿书每日自动生成与发布")
    parser.add_argument("--group", type=str, default="", help="指定使用的锚点组 ID（如 yujie_175_50kg 或 backup_sweet_166）")
    parser.add_argument("--image-model", type=str, default="", help="可选：临时切换生图模型 ID")
    parser.add_argument("--llm-model", type=str, default="", help="可选：临时切换文案/质检模型 ID")
    parser.add_argument("--theme", type=str, default="", help="可选：手动指定今天的主题或穿搭方向")
    parser.add_argument("--raw-prompt", type=str, default="", help="可选：原提示词直出模式（跳过大模型改写）")
    parser.add_argument("--count", type=int, default=0, help="可选：本次生成张数（默认读取 .env 中的 DAILY_IMAGE_COUNT）")
    parser.add_argument("--no-qa", action="store_true", help="跳过自动视觉质检以加快生成速度")
    parser.add_argument("--no-wechat", action="store_true", help="本次不自动存入微信公众号草稿箱")
    parser.add_argument("--schedule", type=str, default="", help="可选：开启每天定时运行，如 --schedule 09:30")
    args = parser.parse_args()

    run_kwargs = {
        "anchor_group": args.group,
        "image_model": args.image_model,
        "llm_model": args.llm_model,
        "custom_theme": args.theme,
        "raw_prompt": args.raw_prompt,
        "image_count": args.count if args.count > 0 else None,
        "enable_qa": not args.no_qa,
        "publish_wechat": not args.no_wechat,
    }

    if args.schedule:
        print(f"⏰ 已启动定时自动化任务：每天 {args.schedule} 自动生成固定人设公众号套图（按 Ctrl+C 退出）")
        schedule.every().day.at(args.schedule).do(run_once_detailed, **run_kwargs)
        while True:
            schedule.run_pending()
            time.sleep(20)
    else:
        run_once_detailed(**run_kwargs)


if __name__ == "__main__":
    main()
