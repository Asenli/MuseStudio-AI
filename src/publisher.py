import os
from pathlib import Path
from typing import Dict, List, Optional

import requests


class WeChatDraftPublisher:
    """微信公众号「图片消息（小绿书）」草稿箱自动上传器（适用于已认证公众号）。"""

    def __init__(self, app_id: Optional[str] = None, app_secret: Optional[str] = None):
        self.app_id = (app_id or os.getenv("WECHAT_APP_ID", "")).strip()
        self.app_secret = (app_secret or os.getenv("WECHAT_APP_SECRET", "")).strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.app_id and self.app_secret)

    def _get_access_token(self) -> str:
        url = "https://api.weixin.qq.com/cgi-bin/token"
        resp = requests.get(
            url,
            params={
                "grant_type": "client_credential",
                "appid": self.app_id,
                "secret": self.app_secret,
            },
            timeout=30,
        )
        data = resp.json()
        if "access_token" not in data:
            raise RuntimeError(f"获取微信 access_token 失败: {data}")
        return data["access_token"]

    def _upload_permanent_image(self, token: str, image_path: Path) -> str:
        url = f"https://api.weixin.qq.com/cgi-bin/material/add_material?access_token={token}&type=image"
        with image_path.open("rb") as f:
            resp = requests.post(url, files={"media": (image_path.name, f, "image/jpeg")}, timeout=60)
        data = resp.json()
        if "media_id" not in data:
            raise RuntimeError(f"上传图片素材失败 ({image_path.name}): {data}")
        return data["media_id"]

    def create_newspic_draft(self, title: str, content: str, image_paths: List[Path]) -> Dict:
        """创建微信公众号图片消息（小绿书）草稿，不直接盲发，由人工在后台一键确认发布。"""
        if not self.is_configured:
            raise RuntimeError("未配置 WECHAT_APP_ID / WECHAT_APP_SECRET")

        token = self._get_access_token()
        image_list = []
        for path in image_paths:
            media_id = self._upload_permanent_image(token, path)
            image_list.append({"image_media_id": media_id})

        url = f"https://api.weixin.qq.com/cgi-bin/draft/add?access_token={token}"
        payload = {
            "articles": [
                {
                    "article_type": "newspic",
                    "title": title[:64],
                    "content": content,
                    "need_open_comment": 1,
                    "only_fans_can_comment": 0,
                    "image_info": {"image_list": image_list},
                }
            ]
        }
        resp = requests.post(url, json=payload, timeout=60)
        data = resp.json()
        if "media_id" not in data:
            raise RuntimeError(f"创建公众号小绿书草稿失败: {data}")
        return data


def notify_feishu(webhook_url: str, title: str, caption: str, outfit: str, output_dir: Path, draft_id: str = "") -> None:
    """推送完成通知到飞书群，提醒人工预览并一键发布。"""
    if not webhook_url:
        return

    lines = [
        f"📸 今日小绿书套图已自动生成！",
        f"标题：{title}",
        f"文案：{caption}",
        f"穿搭：{outfit}",
        f"本地目录：{output_dir}",
    ]
    if draft_id:
        lines.append(f"✅ 已自动存入公众号草稿箱 (media_id: {draft_id})，请去公众号后台点确认发布。")
    else:
        lines.append("ℹ️ 未配置微信接口，已保存到本地目录，可直接上传公众号图片消息。")

    payload = {
        "msg_type": "text",
        "content": {"text": "\n".join(lines)},
    }
    try:
        requests.post(webhook_url, json=payload, timeout=15)
    except Exception as exc:
        print(f"[警告] 飞书通知发送失败: {exc}")
