"""
本地 Web 工作台后端服务（FastAPI）。

功能覆盖：
- 多锚点组管理（备份组/切换不同人设组/新建锚点组/编辑每张锚点固定提示词/上传替换或重抽4张基准图）
- 提示词出图工作台（选择锚点组、AI套图策划模式 / 原提示词直出模式、实时日志、成图预览、保存位置与打开文件夹）
- 历史作品库（扫描 output/ 所有批次、查看文案/打分/成图、一键存公众号草稿）
- 每日定时任务调度（data/scheduler.json 持久化，可指定使用的锚点组）
- 安全配置管理（读写 .env，绝不向前端回传明文密钥）
"""

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.anchor_groups import (
    ANCHOR_FILENAMES,
    ANCHOR_GROUPS_ROOT,
    build_default_anchor_prompts,
    create_group,
    delete_group,
    ensure_default_groups,
    get_active_group_id,
    get_group,
    get_group_dir,
    list_groups,
    set_active_group_id,
    update_group,
)
from src.image_postprocess import process_for_xiaolvshu
from src.publisher import WeChatDraftPublisher
from step1_init_persona import init_group_anchors
from step2_run_daily import BASE_DIR, OUTPUT_ROOT, run_once_detailed

WEB_DIR = BASE_DIR / "web"
ENV_PATH = BASE_DIR / ".env"
ENV_EXAMPLE_PATH = BASE_DIR / ".env.example"
SCHEDULER_PATH = BASE_DIR / "data" / "scheduler.json"
LEGACY_ANCHOR_DIR = BASE_DIR / "assets" / "anchor"

ALLOWED_ANCHOR_NAMES = set(ANCHOR_FILENAMES)

TASKS_LOCK = threading.Lock()
TASKS: Dict[str, Dict[str, Any]] = {}
LATEST_TASK_ID: Optional[str] = None
ACTIVE_TASK_ID: Optional[str] = None
SCHEDULER_STOP = threading.Event()


class GenerateRequest(BaseModel):
    anchor_group: str = Field(default="", description="使用的锚点组 ID，留空用默认组")
    mode: str = Field(default="daily", description="daily=AI套图策划模式, raw=原提示词直出模式")
    prompt: str = Field(default="", description="穿搭主题或直出提示词")
    image_count: int = Field(default=4, ge=1, le=8)
    enable_qa: bool = True
    qa_min_score: int = Field(default=7, ge=1, le=10)
    max_retry: int = Field(default=2, ge=0, le=3)
    add_grain: bool = True
    publish_wechat: bool = True


class CreateGroupRequest(BaseModel):
    group_id: str
    display_name: str
    description: str = ""
    name: str = "新博主"
    city: str = "上海"
    age: int = 25
    vibe: str = ""
    caption_style: str = "微信小绿书极简风：短句 + 1~2个Emoji"
    face_anchor: str
    body_anchor: str
    scene_anchor: str = "真实生活化日常室内或城市街景，自然光影"
    photography_style: str = "普通iPhone原相机直出质感，无过度磨皮和影楼光"
    outfit_pool: List[str] = Field(default_factory=list)
    anchor_prompts: Optional[Dict[str, str]] = None
    auto_generate: bool = False
    set_active: bool = True


class UpdateGroupRequest(BaseModel):
    display_name: Optional[str] = None
    description: Optional[str] = None
    persona: Optional[Dict[str, Any]] = None
    anchor_prompts: Optional[Dict[str, str]] = None


class OpenFolderRequest(BaseModel):
    path: str


class SchedulerConfig(BaseModel):
    enabled: bool = False
    anchor_group: str = ""
    time: str = Field(default="09:30", pattern=r"^\d{2}:\d{2}$")
    theme: str = ""
    image_count: int = Field(default=4, ge=1, le=8)
    enable_qa: bool = True
    publish_wechat: bool = True
    last_run_date: str = ""


class EnvConfigUpdate(BaseModel):
    ark_api_key: Optional[str] = None
    ark_base_url: Optional[str] = None
    ark_image_model: Optional[str] = None
    ark_llm_model: Optional[str] = None
    daily_image_count: Optional[int] = Field(default=None, ge=1, le=8)
    qa_min_score: Optional[int] = Field(default=None, ge=1, le=10)
    max_retry_per_image: Optional[int] = Field(default=None, ge=0, le=3)
    add_subtle_grain: Optional[bool] = None
    wechat_app_id: Optional[str] = None
    wechat_app_secret: Optional[str] = None
    feishu_webhook_url: Optional[str] = None


def _read_env_dict() -> Dict[str, str]:
    target = ENV_PATH if ENV_PATH.exists() else ENV_EXAMPLE_PATH
    result: Dict[str, str] = {}
    if not target.exists():
        return result
    for line in target.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        result[key.strip()] = val.strip()
    return result


def _update_env_file(updates: Dict[str, str]) -> None:
    source = ENV_PATH if ENV_PATH.exists() else ENV_EXAMPLE_PATH
    lines = source.read_text(encoding="utf-8").splitlines() if source.exists() else []

    seen = set()
    new_lines: List[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key}={updates[key]}")
                seen.add(key)
                continue
        new_lines.append(line)

    for key, val in updates.items():
        if key not in seen:
            new_lines.append(f"{key}={val}")

    ENV_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    load_dotenv(ENV_PATH, override=True)


def _load_scheduler_state() -> Dict[str, Any]:
    default = SchedulerConfig().model_dump()
    if not SCHEDULER_PATH.exists():
        return default
    try:
        data = json.loads(SCHEDULER_PATH.read_text(encoding="utf-8"))
        default.update(data)
        return default
    except Exception:
        return default


def _save_scheduler_state(state: Dict[str, Any]) -> None:
    SCHEDULER_PATH.parent.mkdir(parents=True, exist_ok=True)
    SCHEDULER_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _append_task_log(task_id: str, msg: str) -> None:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return
        for line in str(msg).splitlines() or [""]:
            task["logs"].append(line)


def _start_background_task(kind: str, worker_fn) -> str:
    global LATEST_TASK_ID, ACTIVE_TASK_ID
    with TASKS_LOCK:
        if ACTIVE_TASK_ID and TASKS.get(ACTIVE_TASK_ID, {}).get("status") == "running":
            raise HTTPException(
                status_code=409,
                detail=f"已有任务正在运行中 (task_id={ACTIVE_TASK_ID})，请等待当前任务完成。",
            )
        task_id = uuid.uuid4().hex[:10]
        TASKS[task_id] = {
            "task_id": task_id,
            "kind": kind,
            "status": "running",
            "logs": [],
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": "",
            "error": "",
            "result": None,
        }
        LATEST_TASK_ID = task_id
        ACTIVE_TASK_ID = task_id

    def runner() -> None:
        global ACTIVE_TASK_ID
        try:
            res = worker_fn(task_id)
            with TASKS_LOCK:
                TASKS[task_id]["status"] = "succeeded"
                TASKS[task_id]["result"] = res
                TASKS[task_id]["finished_at"] = datetime.now().isoformat(timespec="seconds")
        except Exception as exc:
            _append_task_log(task_id, f"\n❌ 执行失败: {exc}")
            with TASKS_LOCK:
                TASKS[task_id]["status"] = "failed"
                TASKS[task_id]["error"] = str(exc)
                TASKS[task_id]["finished_at"] = datetime.now().isoformat(timespec="seconds")
        finally:
            with TASKS_LOCK:
                if ACTIVE_TASK_ID == task_id:
                    ACTIVE_TASK_ID = None

    threading.Thread(target=runner, daemon=True).start()
    return task_id


def _scheduler_loop() -> None:
    while not SCHEDULER_STOP.is_set():
        try:
            cfg = _load_scheduler_state()
            if cfg.get("enabled"):
                now = datetime.now()
                today = now.strftime("%Y-%m-%d")
                hhmm = now.strftime("%H:%M")
                if hhmm == cfg.get("time") and cfg.get("last_run_date") != today:
                    with TASKS_LOCK:
                        busy = ACTIVE_TASK_ID is not None
                    if not busy:
                        cfg["last_run_date"] = today
                        _save_scheduler_state(cfg)
                        _start_background_task(
                            "scheduled_daily",
                            lambda tid, c=cfg: run_once_detailed(
                                anchor_group=c.get("anchor_group", ""),
                                custom_theme=c.get("theme", ""),
                                image_count=int(c.get("image_count", 4)),
                                enable_qa=bool(c.get("enable_qa", True)),
                                publish_wechat=bool(c.get("publish_wechat", True)),
                                log_fn=lambda m: _append_task_log(tid, m),
                            ),
                        )
        except Exception:
            pass
        SCHEDULER_STOP.wait(15)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load_dotenv(ENV_PATH, override=True)
    ensure_default_groups()
    LEGACY_ANCHOR_DIR.mkdir(parents=True, exist_ok=True)
    ANCHOR_GROUPS_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    thread = threading.Thread(target=_scheduler_loop, daemon=True)
    thread.start()
    yield
    SCHEDULER_STOP.set()


app = FastAPI(title="公众号固定人设小绿书自动化工作台", lifespan=lifespan)

ensure_default_groups()
LEGACY_ANCHOR_DIR.mkdir(parents=True, exist_ok=True)
ANCHOR_GROUPS_ROOT.mkdir(parents=True, exist_ok=True)
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
app.mount("/files/anchor_groups", StaticFiles(directory=str(ANCHOR_GROUPS_ROOT)), name="anchor_group_files")
app.mount("/files/anchor", StaticFiles(directory=str(LEGACY_ANCHOR_DIR)), name="anchor_files")
app.mount("/files/output", StaticFiles(directory=str(OUTPUT_ROOT)), name="output_files")


@app.get("/", response_class=HTMLResponse)
def index() -> FileResponse:
    index_file = WEB_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="找不到前端页面 web/index.html")
    return FileResponse(index_file)


@app.post("/api/generate")
def api_generate(req: GenerateRequest) -> Dict[str, Any]:
    if req.mode == "raw" and not req.prompt.strip():
        raise HTTPException(status_code=400, detail="原提示词直出模式下，提示词不能为空！")

    def worker(task_id: str) -> Dict[str, Any]:
        return run_once_detailed(
            anchor_group=req.anchor_group.strip(),
            custom_theme="" if req.mode == "raw" else req.prompt.strip(),
            raw_prompt=req.prompt.strip() if req.mode == "raw" else "",
            image_count=req.image_count,
            enable_qa=req.enable_qa,
            qa_min_score=req.qa_min_score,
            max_retry=req.max_retry,
            add_grain=req.add_grain,
            publish_wechat=req.publish_wechat,
            log_fn=lambda msg: _append_task_log(task_id, msg),
        )

    task_id = _start_background_task("generate", worker)
    return {"task_id": task_id, "status": "running"}


@app.get("/api/tasks/latest")
def api_latest_task() -> Dict[str, Any]:
    with TASKS_LOCK:
        if not LATEST_TASK_ID or LATEST_TASK_ID not in TASKS:
            return {"task": None}
        return {"task": TASKS[LATEST_TASK_ID]}


@app.get("/api/tasks/{task_id}")
def api_get_task(task_id: str) -> Dict[str, Any]:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        return {"task": task}


def _parse_post_txt(post_file: Path) -> Dict[str, str]:
    if not post_file.exists():
        return {"anchor_group": "", "title": "", "caption": "", "outfit": "", "raw_text": ""}
    raw = post_file.read_text(encoding="utf-8")
    sections = {"anchor_group": "", "title": "", "caption": "", "outfit": "", "raw_text": raw}
    current = ""
    buf: Dict[str, List[str]] = {"anchor_group": [], "title": [], "caption": [], "outfit": []}
    for line in raw.splitlines():
        s = line.strip()
        if s == "锚点组：":
            current = "anchor_group"
        elif s == "标题：":
            current = "title"
        elif s == "小绿书正文文案：":
            current = "caption"
        elif s == "今日锁定穿搭：":
            current = "outfit"
        elif s == "成图列表：":
            current = ""
        elif current in buf:
            buf[current].append(line)
    for key, lines in buf.items():
        sections[key] = "\n".join(lines).strip()
    return sections


@app.get("/api/history")
def api_history() -> Dict[str, Any]:
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    runs: List[Dict[str, Any]] = []
    dirs = [d for d in OUTPUT_ROOT.iterdir() if d.is_dir() and d.name != "fused_template_preview"]
    dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)

    for d in dirs:
        img_files = sorted(
            [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"} and not p.name.startswith("tmp_")]
        )
        if not img_files:
            continue

        report_file = d / "report.json"
        post_info = _parse_post_txt(d / "post.txt")
        qa_map: Dict[str, Any] = {}
        group_name = post_info["anchor_group"]
        if report_file.exists():
            try:
                report_data = json.loads(report_file.read_text(encoding="utf-8"))
                plan = report_data.get("plan", {})
                group_name = report_data.get("anchor_group_name") or group_name
                post_info["title"] = post_info["title"] or plan.get("title", "")
                post_info["caption"] = post_info["caption"] or plan.get("caption", "")
                post_info["outfit"] = post_info["outfit"] or plan.get("outfit", "")
                for item in report_data.get("qa_reports", []):
                    qa_map[item.get("file", "")] = item.get("qa", {})
            except Exception:
                pass

        runs.append({
            "run_id": d.name,
            "anchor_group_name": group_name,
            "output_dir": str(d),
            "title": post_info["title"] or d.name,
            "caption": post_info["caption"],
            "outfit": post_info["outfit"],
            "post_text": post_info["raw_text"],
            "updated_at": datetime.fromtimestamp(d.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "images": [
                {
                    "name": p.name,
                    "url": f"/files/output/{d.name}/{p.name}",
                    "path": str(p),
                    "qa": qa_map.get(p.name, {}),
                }
                for p in img_files
            ],
        })

    return {"output_root": str(OUTPUT_ROOT), "runs": runs}


@app.post("/api/open-folder")
def api_open_folder(req: OpenFolderRequest) -> Dict[str, Any]:
    raw = req.path.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="路径不能为空")

    target = Path(raw)
    if not target.is_absolute():
        target = BASE_DIR / target
    target = target.resolve()
    base_resolved = BASE_DIR.resolve()

    if not target.is_relative_to(base_resolved):
        raise HTTPException(status_code=403, detail="出于安全限制，仅允许打开当前项目目录下的文件夹")

    if target.is_file():
        target = target.parent
    if not target.exists():
        target.mkdir(parents=True, exist_ok=True)

    if sys.platform.startswith("win"):
        os.startfile(str(target))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])
    return {"opened": str(target)}


@app.post("/api/history/{run_id}/publish-wechat")
def api_publish_wechat(run_id: str) -> Dict[str, Any]:
    target_dir = (OUTPUT_ROOT / run_id).resolve()
    if not target_dir.is_relative_to(OUTPUT_ROOT.resolve()) or not target_dir.is_dir():
        raise HTTPException(status_code=404, detail="找不到该生成批次目录")

    load_dotenv(ENV_PATH, override=True)
    publisher = WeChatDraftPublisher()
    if not publisher.is_configured:
        raise HTTPException(status_code=400, detail="请先在「系统配置」中填写微信公众号 AppID 和 AppSecret")

    img_files = sorted(
        [p for p in target_dir.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"} and not p.name.startswith("tmp_")]
    )
    if not img_files:
        raise HTTPException(status_code=400, detail="该目录下没有可上传的图片")

    post_info = _parse_post_txt(target_dir / "post.txt")
    title = post_info["title"] or run_id
    caption = post_info["caption"] or post_info["outfit"] or title
    res = publisher.create_newspic_draft(title=title, content=caption, image_paths=img_files)
    return {"media_id": res.get("media_id", ""), "title": title}


# ================= 多锚点组管理 API =================

@app.get("/api/anchor-groups")
def api_list_anchor_groups() -> Dict[str, Any]:
    return {
        "active_group": get_active_group_id(),
        "groups": list_groups(),
    }


@app.post("/api/anchor-groups")
def api_create_anchor_group(req: CreateGroupRequest) -> Dict[str, Any]:
    persona = {
        "name": req.name.strip() or req.display_name.strip(),
        "city": req.city.strip() or "上海",
        "age": req.age,
        "vibe": req.vibe.strip(),
        "caption_style": req.caption_style.strip(),
        "identity_anchors": {
            "face_anchor": req.face_anchor.strip(),
            "body_anchor": req.body_anchor.strip(),
            "scene_anchor": req.scene_anchor.strip(),
            "photography_style": req.photography_style.strip(),
        },
        "outfit_pool": [x.strip() for x in req.outfit_pool if x.strip()] or ["简约修身日常穿搭"],
        "shot_templates": [
            {"role": "主图-全身日常抓拍", "pose": "自然站立全身抓拍，展现完整穿搭与身材比例"},
            {"role": "图2-半身氛围抓拍", "pose": "自然半身近景抓拍，突出五官神态与穿搭细节"},
            {"role": "图3-侧身动态抓拍", "pose": "行走间自然侧身抓拍，展现线条与随性状态"},
            {"role": "图4-日常氛围空镜", "pose": "无人物入镜的生活细节空镜，提升真实感"},
        ],
    }
    try:
        grp = create_group(
            group_id=req.group_id,
            display_name=req.display_name,
            description=req.description,
            persona=persona,
            anchor_prompts=req.anchor_prompts or build_default_anchor_prompts(persona),
        )
        if req.set_active:
            set_active_group_id(grp["group_id"])
            grp = get_group(grp["group_id"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    task_id = None
    if req.auto_generate:
        gid = grp["group_id"]
        task_id = _start_background_task(
            "rebuild_anchors",
            lambda tid: {"group_id": gid, "anchor_dir": str(init_group_anchors(gid, force=True, log_fn=lambda m: _append_task_log(tid, m)))},
        )
    return {"group": grp, "task_id": task_id}


@app.put("/api/anchor-groups/{group_id}")
def api_update_anchor_group(group_id: str, req: UpdateGroupRequest) -> Dict[str, Any]:
    try:
        grp = update_group(
            group_id=group_id,
            display_name=req.display_name,
            description=req.description,
            persona=req.persona,
            anchor_prompts=req.anchor_prompts,
        )
        return {"group": grp}
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/anchor-groups/{group_id}/activate")
def api_activate_anchor_group(group_id: str) -> Dict[str, Any]:
    try:
        gid = set_active_group_id(group_id)
        return {"active_group": gid, "group": get_group(gid)}
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/anchor-groups/{group_id}")
def api_delete_anchor_group(group_id: str) -> Dict[str, Any]:
    try:
        delete_group(group_id)
        return {"deleted": group_id, "active_group": get_active_group_id()}
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/anchor-groups/{group_id}/upload/{filename}")
async def api_upload_group_anchor(group_id: str, filename: str, file: UploadFile = File(...)) -> Dict[str, Any]:
    if filename not in ALLOWED_ANCHOR_NAMES:
        raise HTTPException(status_code=400, detail=f"仅支持替换以下基准图名称: {sorted(ALLOWED_ANCHOR_NAMES)}")
    gdir = get_group_dir(group_id)
    if not (gdir / "group.json").exists():
        raise HTTPException(status_code=404, detail=f"找不到锚点组: {group_id}")
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="上传文件为空")
    dest = gdir / filename
    process_for_xiaolvshu(raw_bytes, dest, add_subtle_grain=False)
    return {"group_id": group_id, "name": filename, "url": f"/files/anchor_groups/{group_id}/{filename}?t={int(time.time())}"}


@app.post("/api/anchor-groups/{group_id}/rebuild")
async def api_rebuild_group_anchors(group_id: str, files: List[UploadFile] = File(default=[])) -> Dict[str, Any]:
    gdir = get_group_dir(group_id)
    if not (gdir / "group.json").exists():
        raise HTTPException(status_code=404, detail=f"找不到锚点组: {group_id}")

    uploaded_seeds: List[Path] = []
    if files:
        seed_dir = gdir / "seeds"
        seed_dir.mkdir(parents=True, exist_ok=True)
        for idx, f in enumerate(files, 1):
            raw = await f.read()
            if not raw:
                continue
            ext = Path(f.filename or "seed.jpg").suffix.lower() or ".jpg"
            dest = seed_dir / f"custom_seed_{idx:02d}{ext}"
            dest.write_bytes(raw)
            uploaded_seeds.append(dest)

    def worker(task_id: str) -> Dict[str, Any]:
        out = init_group_anchors(
            group_id=group_id,
            seed_images=uploaded_seeds or None,
            force=True,
            log_fn=lambda msg: _append_task_log(task_id, msg),
        )
        return {"group_id": group_id, "anchor_dir": str(out)}

    task_id = _start_background_task("rebuild_anchors", worker)
    return {"task_id": task_id, "status": "running"}


# 兼容旧路径：指向当前默认激活组
@app.get("/api/anchors")
def api_get_anchors() -> Dict[str, Any]:
    grp = get_group()
    return {"anchor_dir": grp["group_dir"], "anchors": grp["anchors"], "group_id": grp["group_id"]}


@app.get("/api/persona")
def api_get_persona() -> Dict[str, Any]:
    return get_group()["persona"]


@app.put("/api/persona")
def api_update_persona(payload: Dict[str, Any]) -> Dict[str, Any]:
    grp = update_group(get_active_group_id(), persona=payload)
    return {"saved": True, "group": grp}


# ================= 定时任务与系统配置 API =================

@app.get("/api/scheduler")
def api_get_scheduler() -> Dict[str, Any]:
    return _load_scheduler_state()


@app.put("/api/scheduler")
def api_update_scheduler(req: SchedulerConfig) -> Dict[str, Any]:
    state = _load_scheduler_state()
    data = req.model_dump()
    if not data["last_run_date"]:
        data["last_run_date"] = state.get("last_run_date", "")
    _save_scheduler_state(data)
    return data


@app.get("/api/config")
def api_get_config() -> Dict[str, Any]:
    env = _read_env_dict()
    api_key = env.get("ARK_API_KEY", "")
    wechat_secret = env.get("WECHAT_APP_SECRET", "")
    return {
        "ark_api_key_set": bool(api_key and "请替换" not in api_key),
        "ark_base_url": env.get("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3"),
        "ark_image_model": env.get("ARK_IMAGE_MODEL", "doubao-seedream-4-0-20260415"),
        "ark_llm_model": env.get("ARK_LLM_MODEL", "doubao-seed-2-1-lite-260915"),
        "daily_image_count": int(env.get("DAILY_IMAGE_COUNT", "4") or 4),
        "qa_min_score": int(env.get("QA_MIN_SCORE", "7") or 7),
        "max_retry_per_image": int(env.get("MAX_RETRY_PER_IMAGE", "2") or 2),
        "add_subtle_grain": env.get("ADD_SUBTLE_GRAIN", "true").lower() == "true",
        "wechat_app_id": env.get("WECHAT_APP_ID", ""),
        "wechat_configured": bool(env.get("WECHAT_APP_ID", "") and wechat_secret),
        "feishu_webhook_url": env.get("FEISHU_WEBHOOK_URL", ""),
        "feishu_configured": bool(env.get("FEISHU_WEBHOOK_URL", "")),
    }


@app.put("/api/config")
def api_update_config(req: EnvConfigUpdate) -> Dict[str, Any]:
    updates: Dict[str, str] = {}
    if req.ark_api_key is not None and req.ark_api_key.strip():
        updates["ARK_API_KEY"] = req.ark_api_key.strip()
    if req.ark_base_url is not None:
        updates["ARK_BASE_URL"] = req.ark_base_url.strip()
    if req.ark_image_model is not None:
        updates["ARK_IMAGE_MODEL"] = req.ark_image_model.strip()
    if req.ark_llm_model is not None:
        updates["ARK_LLM_MODEL"] = req.ark_llm_model.strip()
    if req.daily_image_count is not None:
        updates["DAILY_IMAGE_COUNT"] = str(req.daily_image_count)
    if req.qa_min_score is not None:
        updates["QA_MIN_SCORE"] = str(req.qa_min_score)
    if req.max_retry_per_image is not None:
        updates["MAX_RETRY_PER_IMAGE"] = str(req.max_retry_per_image)
    if req.add_subtle_grain is not None:
        updates["ADD_SUBTLE_GRAIN"] = "true" if req.add_subtle_grain else "false"
    if req.wechat_app_id is not None:
        updates["WECHAT_APP_ID"] = req.wechat_app_id.strip()
    if req.wechat_app_secret is not None and req.wechat_app_secret.strip():
        updates["WECHAT_APP_SECRET"] = req.wechat_app_secret.strip()
    if req.feishu_webhook_url is not None:
        updates["FEISHU_WEBHOOK_URL"] = req.feishu_webhook_url.strip()

    if updates:
        _update_env_file(updates)
    return api_get_config()
