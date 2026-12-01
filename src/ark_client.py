import base64
import io
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from PIL import Image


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
    """火山方舟（ModelArk）统一 API 客户端：文案剧本 + 参考图生图 + 视觉一致性/合规质检。"""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        llm_model: Optional[str] = None,
        image_model: Optional[str] = None,
    ):
        self.api_key = api_key or os.getenv("ARK_API_KEY", "").strip()
        self.base_url = (base_url or os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")).rstrip("/")
        self.llm_model = llm_model or os.getenv("ARK_LLM_MODEL", "doubao-seed-2-1-lite-260915")
        self.image_model = image_model or os.getenv("ARK_IMAGE_MODEL", "doubao-seedream-5-5-261028")

        if not self.api_key or "请替换" in self.api_key:
            raise ValueError("请先在 .env 文件中配置有效的 ARK_API_KEY！")

    @property
    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def chat_json(self, system_prompt: str, user_prompt: str, temperature: float = 0.7) -> Dict[str, Any]:
        """调用多模态语言模型生成结构化 JSON（剧本、文案、分镜 Prompt）。"""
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
        resp = requests.post(url, headers=self._headers, json=payload, timeout=180)
        if not resp.ok and resp.status_code == 400 and "reasoning_effort" in resp.text:
            payload.pop("reasoning_effort", None)
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)
        if not resp.ok:
            raise RuntimeError(f"火山方舟文本接口调用失败 ({resp.status_code}): {resp.text}")

        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        return extract_json_object(content)

    def generate_image(
        self,
        prompt: str,
        reference_images: Optional[List[str | Path]] = None,
        size: str = "1728x2304",
        watermark: bool = False,
    ) -> bytes:
        """
        调用 Seedream 生图接口，强制绑定固定人脸+固定身材锚点图。
        - 当提供多张参考图时，优先以列表形式传入 `image=[...]`；
        - 若所选模型版本仅支持单张参考图，自动降级为传入主锚点图，保证链路不中断。
        """
        url = f"{self.base_url}/images/generations"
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

        resp = requests.post(url, headers=self._headers, json=payload, timeout=180)

        # 兼容部分模型对 size 格式的要求
        if not resp.ok and resp.status_code == 400 and "size" in resp.text.lower():
            payload["size"] = "2K"
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)

        # 若模型限制参考图数量（如最多3张），依次降级为前3张或主锚点图
        if not resp.ok and len(ref_uris) > 3 and resp.status_code == 400:
            payload["image"] = ref_uris[:3]
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)

        # 兼容仅支持单张参考图参数的旧版模型
        if not resp.ok and len(ref_uris) > 1 and resp.status_code == 400:
            payload["image"] = ref_uris[0]
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)

        if not resp.ok:
            raise RuntimeError(f"火山方舟生图接口调用失败 ({resp.status_code}): {resp.text}")

        result = resp.json()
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
        使用多模态模型（Doubao-Seed-2.1-lite）自动质检：
        对比候选图与固定人设锚点图，检查脸部一致、身材一致、畸形穿帮、微信合规性。
        """
        url = f"{self.base_url}/chat/completions"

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
        resp = requests.post(url, headers=self._headers, json=payload, timeout=180)
        if not resp.ok and resp.status_code == 400 and "thinking" in resp.text:
            payload.pop("thinking", None)
            resp = requests.post(url, headers=self._headers, json=payload, timeout=180)
        if not resp.ok:
            raise RuntimeError(f"火山方舟视觉质检调用失败 ({resp.status_code}): {resp.text}")

        raw = resp.json()["choices"][0]["message"]["content"]
        return extract_json_object(raw)
