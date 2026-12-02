import base64
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from PIL import Image

from src.database import check_user_balance, estimate_min_call_cost_micro, get_user_by_id
from src.usage_tracker import DEFAULT_IMAGE_MODELS, DEFAULT_LLM_MODELS, record_usage


def image_to_data_uri(image_path: str | Path, max_dim: Optional[int] = None) -> str:
    """将本地图片编码为 Data URI，用于传入火山方舟多模态/参考图接口。"""
    path = Path(image_path)
    if not path.exists():
        raise FileNotFoundError(f"找不到参考图文件: {path}")

    if max_dim is not None:
        with Image.open(path) as img:
            img = img.convert("RGB")
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85)
            b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
            return f"data:image/jpeg;base64,{b64}"

    ext = path.suffix.lower().lstrip(".")
    mime = "image/jpeg"
    if ext == "png":
        mime = "image/png"
    elif ext in {"webp", "bmp"}:
        mime = f"image/{ext}"

    b64 = base64.b64encode(path.read_bytes()).decode("utf-8")
    return f"data:{mime};base64,{b64}"


def extract_json_object(text: str) -> Dict[str, Any]:
    """从大模型返回文本中稳健提取 JSON 对象。"""
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if fenced:
        cleaned = fenced.group(1)
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


class ArkClient:
    """火山方舟（ModelArk）统一 API 客户端：文案剧本 + 参考图生图 + 视觉一致性/合规质检 + 用量追踪。"""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        llm_model: Optional[str] = None,
        image_model: Optional[str] = None,
        run_id: str = "",
        anchor_group: str = "",
        user_id: Optional[int] = None,
        enforce_balance: bool = False,
    ):
        self.api_key = api_key or os.getenv("ARK_API_KEY", "").strip()
        self.base_url = (base_url or os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")).rstrip("/")
        self.llm_model = (llm_model or os.getenv("ARK_LLM_MODEL", "doubao-seed-2-1-lite-260915")).strip()
        self.image_model = (image_model or os.getenv("ARK_IMAGE_MODEL", "doubao-seedream-4-0-20260415")).strip()
        self.run_id = run_id
        self.anchor_group = anchor_group
        self.user_id = user_id
        self.enforce_balance = enforce_balance

        self.session_usage: Dict[str, Any] = {
            "calls": 0,
            "images_generated": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_cny": 0.0,
            "balance_after_cny": None,
            "models_used": [],
        }

        if not self.api_key or "请替换" in self.api_key:
            raise ValueError("请先在 .env 文件中配置有效的 ARK_API_KEY！")

    @property
    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _ensure_balance(self, model: str, model_type: str) -> None:
        """在发起火山方舟计费请求前校验模型是否启用且用户余额充足（含独立用户折扣率）。"""
        discount_rate = 1.0
        if self.enforce_balance and self.user_id is not None:
            u = get_user_by_id(self.user_id)
            if u:
                discount_rate = float(u.get("discount_rate", 1.0))
        req_micro = estimate_min_call_cost_micro(model, model_type, discount_rate=discount_rate)
        if self.enforce_balance and self.user_id is not None:
            check_user_balance(self.user_id, required_micro=req_micro)

    def _track(
        self,
        action: str,
        model: str,
        model_type: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        images_generated: int = 0,
        duration_ms: int = 0,
    ) -> Dict[str, Any]:
        entry = record_usage(
            action=action,
            model=model,
            model_type=model_type,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            images_generated=images_generated,
            duration_ms=duration_ms,
            run_id=self.run_id,
            anchor_group=self.anchor_group,
            user_id=self.user_id,
            enforce_deduct=True,
        )
        self.session_usage["calls"] += 1
        self.session_usage["images_generated"] += entry["images_generated"]
        self.session_usage["prompt_tokens"] += entry["prompt_tokens"]
        self.session_usage["completion_tokens"] += entry["completion_tokens"]
        self.session_usage["total_tokens"] += entry["total_tokens"]
        self.session_usage["estimated_cost_cny"] = round(
            self.session_usage["estimated_cost_cny"] + entry["estimated_cost_cny"],
            4,
        )
        self.session_usage["balance_after_cny"] = entry.get("balance_after_cny")
        if model not in self.session_usage["models_used"]:
            self.session_usage["models_used"].append(model)
        return entry

    def chat_json(self, system_prompt: str, user_prompt: str, temperature: float = 0.7) -> Dict[str, Any]:
        """调用多模态语言模型生成结构化 JSON（剧本、文案、分镜 Prompt）。"""
        self._ensure_balance(self.llm_model, "llm")
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.llm_model,
            "temperature": temperature,
            "reasoning_effort": "low",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        t0 = time.perf_counter()
        resp = requests.post(url, headers=self._headers, json=payload, timeout=180)
        if not resp.ok and resp.status_code == 400 and "reasoning_effort" in resp.text:
            payload.pop("reasoning_effort", None)
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)
        if not resp.ok:
            raise RuntimeError(f"火山方舟文本接口调用失败 ({resp.status_code}): {resp.text}")

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        data = resp.json()
        usage = data.get("usage") or {}
        self._track(
            action="plan_post",
            model=self.llm_model,
            model_type="llm",
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            total_tokens=usage.get("total_tokens", 0),
            duration_ms=elapsed_ms,
        )

        content = data["choices"][0]["message"]["content"]
        return extract_json_object(content)

    def generate_image(
        self,
        prompt: str,
        reference_images: Optional[List[str | Path]] = None,
        size: str = "1728x2304",
        watermark: bool = False,
        action: str = "generate_image",
    ) -> bytes:
        """
        调用 Seedream 生图接口，强制绑定固定人脸+固定身材锚点图。
        - 当提供多张参考图时，优先以列表形式传入 `image=[...]`；
        - 若所选模型版本限制参考图数量，自动降级，保证链路不中断。
        """
        url = f"{self.base_url}/images/generations"
        self._ensure_balance(self.image_model, "image")
        ref_uris = [image_to_data_uri(p) for p in (reference_images or []) if Path(p).exists()]

        payload: Dict[str, Any] = {
            "model": self.image_model,
            "prompt": prompt,
            "size": size,
            "response_format": "url",
            "watermark": watermark,
        }

        if len(ref_uris) == 1:
            payload["image"] = ref_uris[0]
        elif len(ref_uris) > 1:
            payload["image"] = ref_uris

        t0 = time.perf_counter()
        resp = requests.post(url, headers=self._headers, json=payload, timeout=180)

        if not resp.ok and resp.status_code == 400 and "size" in resp.text.lower():
            payload["size"] = "2K"
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)

        if not resp.ok and len(ref_uris) > 3 and resp.status_code == 400:
            payload["image"] = ref_uris[:3]
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)

        if not resp.ok and len(ref_uris) > 1 and resp.status_code == 400:
            payload["image"] = ref_uris[0]
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)

        if not resp.ok:
            raise RuntimeError(f"火山方舟生图接口调用失败 ({resp.status_code}): {resp.text}")

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        result = resp.json()
        usage = result.get("usage") or {}
        gen_imgs = int(usage.get("generated_images") or len(result.get("data", [])) or 1)
        self._track(
            action=action,
            model=self.image_model,
            model_type="image",
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
            total_tokens=int(usage.get("total_tokens", 0)),
            images_generated=gen_imgs,
            duration_ms=elapsed_ms,
        )

        item = result["data"][0]
        if item.get("b64_json"):
            return base64.b64decode(item["b64_json"])

        img_url = item["url"]
        img_resp = requests.get(img_url, timeout=120)
        img_resp.raise_for_status()
        return img_resp.content

    def inspect_image(
        self,
        candidate_path: str | Path,
        anchor_paths: List[str | Path],
        expected_outfit: str,
        is_empty_scene: bool = False,
    ) -> Dict[str, Any]:
        """
        使用多模态模型自动质检：
        对比候选图与固定人设锚点图，检查脸部一致、身材一致、真实感、畸形穿帮、微信合规性。
        """
        url = f"{self.base_url}/chat/completions"
        self._ensure_balance(self.llm_model, "llm")

        content_blocks: List[Dict[str, Any]] = []
        if is_empty_scene:
            instruction = (
                "你是微信公众号小绿书视觉质检官。请审查下面这张【无人物氛围空镜图】，输出严格 JSON：\n"
                '{"score": 1到10整数, "passed": true/false, "issues": ["问题列表"], "summary": "一句简评"}\n'
                "检查重点：画面是否自然真实（像iPhone随手拍）、无扭曲乱码文字、无违禁元素。"
            )
            content_blocks.append({"type": "text", "text": instruction})
            content_blocks.append({
                "type": "image_url",
                "image_url": {"url": image_to_data_uri(candidate_path, max_dim=768)},
            })
        else:
            instruction = (
                "你是微信公众号固定人设博主的视觉质检官。\n"
                "前面几张图是【固定人设基准图（正脸、双侧脸、全身身材）】，最后一张图是【今日新生成的候选图】。\n"
                f"今日期望穿搭：{expected_outfit}\n\n"
                "请严格从以下 6 个维度审查【最后一张候选图】，并只返回合法 JSON：\n"
                "1. identity_score (1-10): 脸部特征、气质、发型是否与基准图是同一个人？\n"
                "2. body_score (1-10): 身高比例、肩颈锁骨、腰臀比、腿部线条是否与基准图保持一致，无畸形拉长？\n"
                "3. realism_score (1-10): 是否像真实手机原相机实拍（皮肤与鼻子过渡自然、无假鼻头高光/生硬鼻影、远景脸部清晰不崩、背景真实自然），没有明显AI塑料磨皮感？\n"
                "4. outfit_match (true/false): 穿搭是否符合今日期望穿搭？\n"
                "5. artifact_free (true/false): 手指数量、肢体结构、背景文字与配饰是否自然无明显AI穿帮？\n"
                "6. wechat_safe (true/false): 是否符合微信公众号健康合规规范（无过度暴露/低俗风险）？\n\n"
                "返回格式示例：\n"
                '{"score": 8, "identity_score": 8, "body_score": 9, "realism_score": 8, "outfit_match": true, '
                '"artifact_free": true, "wechat_safe": true, "passed": true, "issues": [], "summary": "人物与身材高度一致，质感自然真实"}'
            )
            content_blocks.append({"type": "text", "text": instruction})
            for p in anchor_paths:
                if Path(p).exists():
                    content_blocks.append({
                        "type": "image_url",
                        "image_url": {"url": image_to_data_uri(p, max_dim=768)},
                    })
            content_blocks.append({
                "type": "image_url",
                "image_url": {"url": image_to_data_uri(candidate_path, max_dim=768)},
            })

        payload = {
            "model": self.llm_model,
            "temperature": 0.1,
            "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": content_blocks}],
        }
        t0 = time.perf_counter()
        resp = requests.post(url, headers=self._headers, json=payload, timeout=180)
        if not resp.ok and resp.status_code == 400 and "thinking" in resp.text:
            payload.pop("thinking", None)
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)
        if not resp.ok:
            raise RuntimeError(f"火山方舟视觉质检调用失败 ({resp.status_code}): {resp.text}")

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        data = resp.json()
        usage = data.get("usage") or {}
        self._track(
            action="inspect_image",
            model=self.llm_model,
            model_type="llm",
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            total_tokens=usage.get("total_tokens", 0),
            duration_ms=elapsed_ms,
        )

        raw = data["choices"][0]["message"]["content"]
        return extract_json_object(raw)

    def inspect_scene_swap(
        self,
        candidate_path: str | Path,
        subject_path: str | Path,
        background_path: Optional[str | Path] = None,
        outfit_path: Optional[str | Path] = None,
        outfit_prompt: str = "",
        swap_mode: str = "bg_only",
    ) -> Dict[str, Any]:
        """
        多模态视觉质检（支持仅换背景 / 人不变换穿搭 / 换穿搭+换背景三种模式）：
        按对应参考图对比合成候选图，检查人物身份比例、穿搭匹配度、目标背景还原与真实光影质感。
        """
        url = f"{self.base_url}/chat/completions"
        self._ensure_balance(self.llm_model, "llm")

        content_blocks: List[Dict[str, Any]] = []
        ref_lines: List[str] = ["第1张：源人物参考图（需严格保留该女性的身份/体型比例/站姿/手持手机姿态）"]
        img_paths: List[Path] = [Path(subject_path)]

        if swap_mode in {"outfit_only", "both"} and outfit_path and Path(outfit_path).exists():
            idx = len(img_paths) + 1
            ref_lines.append(f"第{idx}张：目标穿搭参考图（需将其上衣/裙装/裤装/鞋袜/包包换穿到第1张人物身上）")
            img_paths.append(Path(outfit_path))

        if swap_mode in {"bg_only", "both"} and background_path and Path(background_path).exists():
            idx = len(img_paths) + 1
            ref_lines.append(f"第{idx}张：目标背景参考图（需完整保留其室内外环境、镜框/墙面/地板与光照，且不保留原图人物或水印）")
            img_paths.append(Path(background_path))

        cand_idx = len(img_paths) + 1
        ref_lines.append(f"第{cand_idx}张：最终合成候选图")

        outfit_note = f"目标穿搭文字说明：{outfit_prompt.strip()}\n" if outfit_prompt.strip() else ""
        if swap_mode == "outfit_only":
            mode_rules = (
                "1. subject_score (1-10): 人物脸部/遮脸持机姿势、发型、纤细身材比例与站姿动作是否与第1张完全一致？\n"
                "2. outfit_score (1-10): 人物全身穿搭是否准确更换为目标穿搭（参考穿搭图/文字说明），衣服褶皱与贴合度是否自然？\n"
                "3. background_score (1-10): 第1张原本的环境/镜框/墙壁/地板背景与原本光照是否被完整保留，未出现背景乱改？\n"
                "4. realism_score (1-10): 新衣服的光影色温是否融入原环境，无假贴图/AI塑料感，像真实手机实拍？\n"
            )
        elif swap_mode == "both":
            mode_rules = (
                "1. subject_score (1-10): 人物身份、身材比例、站姿与持机姿势是否完整保留自第1张？\n"
                "2. outfit_score (1-10): 人物全身穿搭是否准确替换为目标穿搭参考图/文字描述，无穿错原衣服或错穿背景图衣物？\n"
                "3. background_score (1-10): 背景是否准确替换为目标背景环境，干净清除源背景/水印？\n"
                "4. realism_score (1-10): 人+新衣+新景光影色温是否统一和谐，脚底阴影与地面接触真实，像手机直出？\n"
            )
        else:
            mode_rules = (
                "1. subject_score (1-10): 人物穿搭、动作、持手机自拍姿态、身材比例是否准确来自第1张，未误穿其他图的衣物？\n"
                "2. outfit_score (1-10): 原图服装鞋包细节是否完整保留、无多余拼接或残影？\n"
                "3. background_score (1-10): 背景是否准确替换为目标背景图环境，干净清除源旧背景元素与任何角落水印？\n"
                "4. realism_score (1-10): 人物光影色温是否与新环境融为一体，脚底接触阴影真实，像真手机实拍而非AI绘图？\n"
            )

        instruction = (
            "你是专业摄影修图与视觉合成质检官。\n"
            f"当前模式：{swap_mode}\n"
            "图片顺序：\n- " + "\n- ".join(ref_lines) + "\n"
            f"{outfit_note}\n"
            "请严格打分并仅返回合法 JSON：\n"
            f"{mode_rules}"
            "5. score (1-10): 综合质量评分；passed (true/false): 综合>=7且无明显穿帮则为true。\n"
            '返回示例：{"score": 9, "subject_score": 9, "outfit_score": 9, "background_score": 9, "realism_score": 8, '
            '"passed": true, "issues": [], "summary": "人物比例与目标效果准确一致，光影融洽像手机直出实拍"}'
        )

        content_blocks.append({"type": "text", "text": instruction})
        for p in img_paths:
            content_blocks.append({"type": "image_url", "image_url": {"url": image_to_data_uri(p, max_dim=768)}})
        content_blocks.append({"type": "image_url", "image_url": {"url": image_to_data_uri(candidate_path, max_dim=768)}})

        payload = {
            "model": self.llm_model,
            "temperature": 0.1,
            "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": content_blocks}],
        }
        t0 = time.perf_counter()
        resp = requests.post(url, headers=self._headers, json=payload, timeout=180)
        if not resp.ok and resp.status_code == 400 and "thinking" in resp.text:
            payload.pop("thinking", None)
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)
        if not resp.ok:
            raise RuntimeError(f"火山方舟换背景质检调用失败 ({resp.status_code}): {resp.text}")

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        data = resp.json()
        usage = data.get("usage") or {}
        self._track(
            action="inspect_scene_swap",
            model=self.llm_model,
            model_type="llm",
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            total_tokens=usage.get("total_tokens", 0),
            duration_ms=elapsed_ms,
        )

        raw = data["choices"][0]["message"]["content"]
        return extract_json_object(raw)

    def list_remote_models(self) -> Dict[str, List[Dict[str, str]]]:
        """拉取火山方舟控制台已发布的生图与多模态语言模型列表，并与本地推荐清单合并。"""
        image_map: Dict[str, Dict[str, str]] = {m["id"]: dict(m) for m in DEFAULT_IMAGE_MODELS}
        llm_map: Dict[str, Dict[str, str]] = {m["id"]: dict(m) for m in DEFAULT_LLM_MODELS}

        try:
            resp = requests.get(f"{self.base_url}/models", headers=self._headers, timeout=12)
            if resp.ok:
                for m in resp.json().get("data", []):
                    if m.get("status") == "Retiring":
                        continue
                    mid = m.get("id", "")
                    if not mid:
                        continue
                    domain = m.get("domain", "")
                    name = m.get("name", mid)
                    if domain == "ImageGeneration":
                        image_map.setdefault(mid, {"id": mid, "label": f"{name} ({mid})", "price_note": "云端同步"})
                    elif domain in {"VLM", "LLM"}:
                        llm_map.setdefault(mid, {"id": mid, "label": f"{name} ({mid})", "price_note": "云端同步"})
        except Exception:
            pass

        return {
            "image_models": list(image_map.values()),
            "llm_models": list(llm_map.values()),
        }
