"""
多锚点组（Multi-Anchor-Group）存储与管理模块。

每套人设锚点组存放在 `assets/anchor_groups/<group_id>/` 下，结构为：
- group.json             ：人设档案（persona）+ 4 张锚点各自固定的风格总结提示词（anchor_prompts）
- 01_face_front.jpg      ：正脸基准
- 02_face_left45.jpg     ：侧脸 A (45°)
- 03_face_right45.jpg    ：侧脸 B (反向 45°)
- 04_body_full.jpg       ：全身身材基准
"""

import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
ANCHOR_GROUPS_ROOT = BASE_DIR / "assets" / "anchor_groups"
LEGACY_ANCHOR_DIR = BASE_DIR / "assets" / "anchor"
LEGACY_PERSONA_PATH = BASE_DIR / "persona.json"
ACTIVE_GROUP_FILE = BASE_DIR / "data" / "active_group.json"

ANCHOR_FILENAMES = (
    "01_face_front.jpg",
    "02_face_left45.jpg",
    "03_face_right45.jpg",
    "04_body_full.jpg",
)

ANCHOR_LABELS = {
    "01_face_front.jpg": "1. 正脸基准",
    "02_face_left45.jpg": "2. 侧脸 A (45°)",
    "03_face_right45.jpg": "3. 侧脸 B (反向 45°)",
    "04_body_full.jpg": "4. 全身身材基准",
}

GROUP_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{2,40}$")


def validate_group_id(group_id: str) -> str:
    gid = group_id.strip()
    if not GROUP_ID_RE.match(gid):
        raise ValueError("锚点组 ID 仅支持 2~40 位英文字母、数字、下划线或短横线（如 yujie_175_50kg）")
    return gid


def get_group_dir(group_id: str) -> Path:
    gid = validate_group_id(group_id)
    return ANCHOR_GROUPS_ROOT / gid


def build_default_anchor_prompts(persona: Dict[str, Any]) -> Dict[str, str]:
    """根据人设档案生成 4 张基础锚点图各自对应的固定风格总结提示词。"""
    anchors = persona.get("identity_anchors", {})
    face = anchors.get("face_anchor", "")
    body = anchors.get("body_anchor", "")
    scene = anchors.get("scene_anchor", "")
    photo = anchors.get("photography_style", "")
    default_outfit = (persona.get("outfit_pool") or ["简约修身日常穿搭"])[0]

    return {
        "01_face_front.jpg": (
            f"【正脸固定提示词】{face}。"
            f"正面清晰近景头肩照，五官完全无遮挡，神态自然放松；"
            f"场景参考：{scene}；画质：{photo}。"
        ),
        "02_face_left45.jpg": (
            f"【侧脸A固定提示词】严格保持正脸同一位女性：{face}。"
            f"头部向画面右侧转动45度展现清晰侧脸轮廓、鼻梁弧度与下颌线，头肩近景；"
            f"场景参考：{scene}；画质：{photo}。"
        ),
        "03_face_right45.jpg": (
            f"【侧脸B固定提示词】严格保持正脸同一位女性：{face}。"
            f"头部向画面左侧转动45度展现另一侧清晰侧脸轮廓与耳侧碎发，头肩近景；"
            f"场景参考：{scene}；画质：{photo}。"
        ),
        "04_body_full.jpg": (
            f"【全身身材固定提示词】严格保持前3张基准图同一位女性的面部五官与气质：{face}。"
            f"全身站姿从头顶到鞋底完整入镜，{body}。"
            f"穿搭参考：{default_outfit}；场景参考：{scene}；画质：{photo}。"
        ),
    }


def ensure_default_groups() -> None:
    """首次升级时，将现有 assets/anchor/ 自动备份为一个独立的备份锚点组。"""
    ANCHOR_GROUPS_ROOT.mkdir(parents=True, exist_ok=True)
    backup_id = "backup_sweet_166"
    backup_dir = ANCHOR_GROUPS_ROOT / backup_id
    backup_meta = backup_dir / "group.json"

    if not backup_meta.exists() and LEGACY_ANCHOR_DIR.exists():
        existing_imgs = [LEGACY_ANCHOR_DIR / name for name in ANCHOR_FILENAMES if (LEGACY_ANCHOR_DIR / name).exists()]
        if existing_imgs:
            backup_dir.mkdir(parents=True, exist_ok=True)
            for src in existing_imgs:
                shutil.copy2(src, backup_dir / src.name)

            persona = {}
            if LEGACY_PERSONA_PATH.exists():
                persona = json.loads(LEGACY_PERSONA_PATH.read_text(encoding="utf-8"))

            group_data = {
                "group_id": backup_id,
                "display_name": "备份锚点组 · 温柔自然日常 (166cm/45kg)",
                "description": "由原有 4 张基础锚点图自动备份，保留 166cm / 45kg 清透日常风格。",
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "use_seeds_for_front": True,
                "seed_images": [
                    "assets/fusion_inputs/src2_upload1_face.jpg",
                    "assets/fusion_inputs/src3_upload2_face.jpg",
                ],
                "persona": persona,
                "anchor_prompts": build_default_anchor_prompts(persona),
            }
            backup_meta.write_text(json.dumps(group_data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_active_group_id() -> str:
    ensure_default_groups()
    if ACTIVE_GROUP_FILE.exists():
        try:
            gid = json.loads(ACTIVE_GROUP_FILE.read_text(encoding="utf-8")).get("active_group", "")
            if gid and (ANCHOR_GROUPS_ROOT / gid / "group.json").exists():
                return gid
        except Exception:
            pass

    groups = list_groups()
    if groups:
        return groups[0]["group_id"]
    return "backup_sweet_166"


def set_active_group_id(group_id: str) -> str:
    gid = validate_group_id(group_id)
    if not (ANCHOR_GROUPS_ROOT / gid / "group.json").exists():
        raise FileNotFoundError(f"锚点组不存在: {gid}")
    ACTIVE_GROUP_FILE.parent.mkdir(parents=True, exist_ok=True)
    ACTIVE_GROUP_FILE.write_text(json.dumps({"active_group": gid}, ensure_ascii=False, indent=2), encoding="utf-8")
    return gid


def _format_group_payload(group_dir: Path, active_id: str) -> Dict[str, Any]:
    meta_path = group_dir / "group.json"
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    gid = data["group_id"]
    persona = data.get("persona", {})
    anchor_prompts = data.get("anchor_prompts") or build_default_anchor_prompts(persona)

    anchors = []
    for name in ANCHOR_FILENAMES:
        img_path = group_dir / name
        exists = img_path.exists()
        mtime = int(img_path.stat().st_mtime) if exists else 0
        anchors.append({
            "name": name,
            "label": ANCHOR_LABELS.get(name, name),
            "exists": exists,
            "url": f"/files/anchor_groups/{gid}/{name}?t={mtime}" if exists else "",
            "path": str(img_path),
            "prompt": anchor_prompts.get(name, ""),
        })

    return {
        "group_id": gid,
        "display_name": data.get("display_name", gid),
        "description": data.get("description", ""),
        "created_at": data.get("created_at", ""),
        "is_active": gid == active_id,
        "group_dir": str(group_dir),
        "use_seeds_for_front": bool(data.get("use_seeds_for_front", False)),
        "seed_images": data.get("seed_images", []),
        "persona": persona,
        "anchor_prompts": anchor_prompts,
        "anchors": anchors,
    }


def list_groups() -> List[Dict[str, Any]]:
    ensure_default_groups()
    if not ANCHOR_GROUPS_ROOT.exists():
        return []
    active_id = ""
    if ACTIVE_GROUP_FILE.exists():
        try:
            active_id = json.loads(ACTIVE_GROUP_FILE.read_text(encoding="utf-8")).get("active_group", "")
        except Exception:
            active_id = ""

    items: List[Dict[str, Any]] = []
    for d in sorted(ANCHOR_GROUPS_ROOT.iterdir(), key=lambda p: p.name):
        if d.is_dir() and (d / "group.json").exists():
            items.append(_format_group_payload(d, active_id))

    if items and not any(x["is_active"] for x in items):
        items[0]["is_active"] = True
    return items


def get_group(group_id: Optional[str] = None) -> Dict[str, Any]:
    ensure_default_groups()
    gid = validate_group_id(group_id) if group_id else get_active_group_id()
    gdir = ANCHOR_GROUPS_ROOT / gid
    if not (gdir / "group.json").exists():
        raise FileNotFoundError(f"找不到锚点组: {gid}")
    return _format_group_payload(gdir, get_active_group_id())


def get_group_anchor_images(group_id: Optional[str] = None) -> List[Path]:
    grp = get_group(group_id)
    gdir = Path(grp["group_dir"])
    imgs = [gdir / name for name in ANCHOR_FILENAMES if (gdir / name).exists()]
    if not imgs:
        raise FileNotFoundError(
            f"锚点组「{grp['display_name']}」({grp['group_id']}) 尚未生成基础锚点图，请先在工作台生成或上传 4 张基础图。"
        )
    return imgs


def create_group(
    group_id: str,
    display_name: str,
    description: str = "",
    persona: Optional[Dict[str, Any]] = None,
    anchor_prompts: Optional[Dict[str, str]] = None,
    seed_images: Optional[List[str]] = None,
    use_seeds_for_front: bool = False,
) -> Dict[str, Any]:
    gid = validate_group_id(group_id)
    gdir = ANCHOR_GROUPS_ROOT / gid
    if (gdir / "group.json").exists():
        raise ValueError(f"锚点组 ID 已存在: {gid}")

    base_persona = persona
    if not base_persona:
        base_persona = json.loads(LEGACY_PERSONA_PATH.read_text(encoding="utf-8")) if LEGACY_PERSONA_PATH.exists() else {}

    gdir.mkdir(parents=True, exist_ok=True)
    final_prompts = anchor_prompts or build_default_anchor_prompts(base_persona)
    payload = {
        "group_id": gid,
        "display_name": display_name.strip() or gid,
        "description": description.strip(),
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "use_seeds_for_front": use_seeds_for_front,
        "seed_images": seed_images or [],
        "persona": base_persona,
        "anchor_prompts": final_prompts,
    }
    (gdir / "group.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return get_group(gid)


def update_group(
    group_id: str,
    display_name: Optional[str] = None,
    description: Optional[str] = None,
    persona: Optional[Dict[str, Any]] = None,
    anchor_prompts: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    gid = validate_group_id(group_id)
    meta_path = ANCHOR_GROUPS_ROOT / gid / "group.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"找不到锚点组: {gid}")

    data = json.loads(meta_path.read_text(encoding="utf-8"))
    if display_name is not None:
        data["display_name"] = display_name.strip() or gid
    if description is not None:
        data["description"] = description.strip()
    if persona is not None:
        data["persona"] = persona
    if anchor_prompts is not None:
        data["anchor_prompts"] = anchor_prompts

    meta_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return get_group(gid)


def delete_group(group_id: str) -> None:
    gid = validate_group_id(group_id)
    groups = list_groups()
    if len(groups) <= 1:
        raise ValueError("至少需要保留 1 个锚点组，不能全部删除")
    gdir = ANCHOR_GROUPS_ROOT / gid
    if not gdir.exists():
        raise FileNotFoundError(f"锚点组不存在: {gid}")
    shutil.rmtree(gdir)
    remaining = list_groups()
    if remaining and get_active_group_id() == gid:
        set_active_group_id(remaining[0]["group_id"])
