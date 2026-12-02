"""
本地 Web 工作台后端服务（FastAPI）。

功能覆盖：
- 多用户账号登录 / 注册 / 会话鉴权 / 余额实时扣费与余额不足拦截
- 支付宝充值（官方 RSA2 电脑网站支付 + 沙箱/本地测试收银台 + 异步验签回调 + 主动查单）
- 超级管理员后台（模型计费定价管理、全站用户用量与消费明细、手动调账、全站充值订单）
- 多锚点组管理、提示词出图工作台、历史作品库、每日定时调度与安全配置管理
"""

import csv
import io
import json
import os
import re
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
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.alipay_service import (
    build_page_pay_url,
    get_alipay_public_status,
    is_mock_mode,
    query_trade_status,
    verify_notify_signature,
)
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
from src.ark_client import ArkClient
from src.database import (
    InsufficientBalanceError,
    admin_adjust_balance,
    admin_reset_user_password,
    authenticate_user,
    cancel_recharge_order,
    check_user_balance,
    complete_recharge_order,
    create_recharge_order,
    create_session,
    create_user,
    delete_other_sessions,
    delete_session,
    ensure_model_pricing_exists,
    estimate_min_call_cost_micro,
    get_admin_overview,
    get_default_admin_id,
    get_recharge_order,
    get_run_owners,
    get_user_by_id,
    get_user_by_session,
    init_db,
    list_balance_transactions,
    list_model_pricing,
    list_recharge_orders,
    list_user_sessions,
    list_users_with_stats,
    query_balance_transactions,
    set_user_status,
    update_recharge_pay_url,
    update_user_password,
    update_user_profile,
    upsert_model_pricing,
)
from src.image_postprocess import process_for_xiaolvshu
from src.publisher import WeChatDraftPublisher
from src.scene_swap import run_scene_swap
from src.usage_tracker import (
    DEFAULT_IMAGE_MODELS,
    DEFAULT_LLM_MODELS,
    clear_usage_logs,
    get_usage_summary,
)
from step1_init_persona import init_group_anchors
from step2_run_daily import BASE_DIR, OUTPUT_ROOT, run_once_detailed

MODEL_CACHE: Dict[str, Any] = {"data": None}

WEB_DIR = BASE_DIR / "web"
ENV_PATH = BASE_DIR / ".env"
ENV_EXAMPLE_PATH = BASE_DIR / ".env.example"
SCHEDULER_PATH = BASE_DIR / "data" / "scheduler.json"
LEGACY_ANCHOR_DIR = BASE_DIR / "assets" / "anchor"

COOKIE_NAME = "ms_session"
ALLOWED_ANCHOR_NAMES = set(ANCHOR_FILENAMES)
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_-]{3,32}$")

TASKS_LOCK = threading.Lock()
TASKS: Dict[str, Dict[str, Any]] = {}
LATEST_TASK_BY_USER: Dict[int, str] = {}
ACTIVE_TASK_ID: Optional[str] = None
SCHEDULER_STOP = threading.Event()


# ================= 请求体模型 =================

class RegisterRequest(BaseModel):
    username: str
    password: str
    display_name: str = ""


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


class GenerateRequest(BaseModel):
    anchor_group: str = Field(default="", description="使用的锚点组 ID，留空用默认组")
    image_model: str = Field(default="", description="可选：本次切换的生图模型 ID，留空用默认配置")
    llm_model: str = Field(default="", description="可选：本次切换的文案/质检模型 ID，留空用默认配置")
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
    image_model: str = ""
    llm_model: str = ""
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
    alipay_mode: Optional[str] = None
    alipay_app_id: Optional[str] = None
    alipay_private_key: Optional[str] = None
    alipay_public_key: Optional[str] = None
    alipay_gateway: Optional[str] = None
    alipay_notify_url: Optional[str] = None
    alipay_return_url: Optional[str] = None
    alipay_allow_mock: Optional[bool] = None


class RechargeCreateRequest(BaseModel):
    amount_cny: float = Field(ge=0.01, le=10000.0)


class AdminCreateUserRequest(BaseModel):
    username: str
    password: str
    display_name: str = ""
    role: str = "user"
    initial_balance_cny: float = Field(default=0.0, ge=0.0, le=100000.0)


class AdminAdjustBalanceRequest(BaseModel):
    delta_cny: float
    note: str = ""


class AdminUpdateUserStatusRequest(BaseModel):
    is_active: Optional[bool] = None
    role: Optional[str] = None
    discount_rate: Optional[float] = Field(default=None, ge=0.0, le=5.0)


class UpdateProfileRequest(BaseModel):
    display_name: str


class AdminResetPasswordRequest(BaseModel):
    new_password: str


class AdminPricingUpdateRequest(BaseModel):
    model_type: str = "llm"
    display_name: str = ""
    billing_mode: str = "token"
    price_per_image_cny: float = Field(default=0.0, ge=0.0)
    price_per_1k_input_cny: float = Field(default=0.0, ge=0.0)
    price_per_1k_output_cny: float = Field(default=0.0, ge=0.0)
    enabled: bool = True


# ================= 环境与状态读写 =================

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


# ================= 鉴权与余额预检 =================

def _extract_token(request: Request) -> str:
    cookie_tok = request.cookies.get(COOKIE_NAME, "").strip()
    if cookie_tok:
        return cookie_tok
    auth_hdr = request.headers.get("Authorization", "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return ""


def get_optional_user(request: Request) -> Optional[Dict[str, Any]]:
    tok = _extract_token(request)
    if not tok:
        return None
    return get_user_by_session(tok)


def require_user(request: Request) -> Dict[str, Any]:
    user = get_optional_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录账号后再继续操作")
    if not user.get("is_active", True):
        raise HTTPException(status_code=403, detail="当前账号已被停用，请联系超级管理员")
    return user


def require_superadmin(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    if user.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="仅超级管理员可执行此操作")
    return user


def _preflight_balance_check(
    user_id: int,
    image_model: str = "",
    llm_model: str = "",
    check_llm: bool = True,
) -> None:
    env = _read_env_dict()
    eff_img = image_model.strip() or env.get("ARK_IMAGE_MODEL", "doubao-seedream-4-0-20260415")
    eff_llm = llm_model.strip() or env.get("ARK_LLM_MODEL", "doubao-seed-2-1-lite-260915")
    u = get_user_by_id(user_id)
    discount_rate = float(u.get("discount_rate", 1.0)) if u else 1.0
    try:
        req_micro = estimate_min_call_cost_micro(eff_img, "image", discount_rate=discount_rate)
        if check_llm:
            req_micro += estimate_min_call_cost_micro(eff_llm, "llm", discount_rate=discount_rate)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        check_user_balance(user_id, required_micro=req_micro)
    except InsufficientBalanceError as exc:
        raise HTTPException(
            status_code=402,
            detail=f"{exc} 请前往「用量与钱包」完成支付宝充值后再生成。",
        )


def _format_price_note(pricing: Dict[str, Any]) -> str:
    mode = pricing.get("billing_mode", "token")
    p_img = float(pricing.get("price_per_image_cny", 0.0))
    p_in = float(pricing.get("price_per_1k_input_cny", 0.0))
    p_out = float(pricing.get("price_per_1k_output_cny", 0.0))
    if mode == "per_image":
        return f"¥{p_img:.4g}/张"
    if mode == "hybrid":
        return f"¥{p_img:.4g}/张 + ¥{p_in:.4g}/k"
    return f"输入 ¥{p_in:.4g} · 输出 ¥{p_out:.4g}/k"


# ================= 后台任务管理 =================

def _append_task_log(task_id: str, msg: str) -> None:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return
        for line in str(msg).splitlines() or [""]:
            task["logs"].append(line)


def _start_background_task(
    kind: str,
    worker_fn,
    owner_user_id: Optional[int] = None,
    owner_username: str = "",
) -> str:
    global ACTIVE_TASK_ID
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
            "owner_user_id": owner_user_id,
            "owner_username": owner_username,
            "status": "running",
            "logs": [],
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": "",
            "error": "",
            "result": None,
        }
        if owner_user_id is not None:
            LATEST_TASK_BY_USER[int(owner_user_id)] = task_id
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
                        admin_uid = get_default_admin_id()
                        check_user_balance(admin_uid, required_micro=1)
                        cfg["last_run_date"] = today
                        _save_scheduler_state(cfg)
                        _start_background_task(
                            "scheduled_daily",
                            lambda tid, c=cfg, uid=admin_uid: run_once_detailed(
                                anchor_group=c.get("anchor_group", ""),
                                image_model=c.get("image_model", ""),
                                llm_model=c.get("llm_model", ""),
                                custom_theme=c.get("theme", ""),
                                image_count=int(c.get("image_count", 4)),
                                enable_qa=bool(c.get("enable_qa", True)),
                                publish_wechat=bool(c.get("publish_wechat", True)),
                                user_id=uid,
                                enforce_balance=True,
                                log_fn=lambda m: _append_task_log(tid, m),
                            ),
                            owner_user_id=admin_uid,
                            owner_username="scheduler",
                        )
        except Exception:
            pass
        SCHEDULER_STOP.wait(15)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load_dotenv(ENV_PATH, override=True)
    init_db()
    ensure_default_groups()
    LEGACY_ANCHOR_DIR.mkdir(parents=True, exist_ok=True)
    ANCHOR_GROUPS_ROOT.mkdir(parents=True, exist_ok=True)
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    thread = threading.Thread(target=_scheduler_loop, daemon=True)
    thread.start()
    yield
    SCHEDULER_STOP.set()


app = FastAPI(title="MuseStudio AI · 多用户计费与自动化工作台", lifespan=lifespan)

load_dotenv(ENV_PATH, override=True)
init_db()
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


# ================= 账号认证 API =================

@app.post("/api/auth/register")
def api_auth_register(req: RegisterRequest, response: Response) -> Dict[str, Any]:
    uname = req.username.strip()
    if not USERNAME_RE.match(uname):
        raise HTTPException(status_code=400, detail="用户名需为 3~32 位字母、数字、下划线或连字符")
    try:
        user = create_user(
            username=uname,
            password=req.password,
            display_name=req.display_name,
            role="user",
            initial_balance_cny=0.0,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    token = create_session(int(user["id"]))
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=7 * 86400,
    )
    return {"user": user, "alipay_status": get_alipay_public_status()}


@app.post("/api/auth/login")
def api_auth_login(req: LoginRequest, response: Response) -> Dict[str, Any]:
    try:
        user = authenticate_user(req.username, req.password)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if not user:
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    token = create_session(int(user["id"]))
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=7 * 86400,
    )
    return {"user": user, "alipay_status": get_alipay_public_status()}


@app.post("/api/auth/logout")
def api_auth_logout(request: Request, response: Response) -> Dict[str, Any]:
    tok = _extract_token(request)
    if tok:
        delete_session(tok)
    response.delete_cookie(key=COOKIE_NAME)
    return {"ok": True}


@app.get("/api/auth/me")
def api_auth_me(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    return {"user": user, "alipay_status": get_alipay_public_status()}


@app.post("/api/auth/change-password")
def api_auth_change_password(
    req: ChangePasswordRequest,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    try:
        update_user_password(int(user["id"]), req.old_password, req.new_password)
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.put("/api/auth/profile")
def api_auth_update_profile(
    req: UpdateProfileRequest,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    try:
        updated = update_user_profile(int(user["id"]), req.display_name)
        return {"user": updated}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/auth/sessions")
def api_auth_sessions(
    request: Request,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    tok = _extract_token(request)
    return {"sessions": list_user_sessions(int(user["id"]), current_token=tok)}


@app.post("/api/auth/logout-others")
def api_auth_logout_others(
    request: Request,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    tok = _extract_token(request)
    removed = delete_other_sessions(int(user["id"]), keep_token=tok)
    return {"removed": removed}


# ================= 创作生成与任务查询 API =================

@app.post("/api/generate")
def api_generate(req: GenerateRequest, user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    if req.mode == "raw" and not req.prompt.strip():
        raise HTTPException(status_code=400, detail="原提示词直出模式下，提示词不能为空！")

    _preflight_balance_check(
        user_id=int(user["id"]),
        image_model=req.image_model,
        llm_model=req.llm_model,
        check_llm=(req.mode != "raw" or req.enable_qa),
    )

    def worker(task_id: str) -> Dict[str, Any]:
        return run_once_detailed(
            anchor_group=req.anchor_group.strip(),
            image_model=req.image_model.strip(),
            llm_model=req.llm_model.strip(),
            custom_theme="" if req.mode == "raw" else req.prompt.strip(),
            raw_prompt=req.prompt.strip() if req.mode == "raw" else "",
            image_count=req.image_count,
            enable_qa=req.enable_qa,
            qa_min_score=req.qa_min_score,
            max_retry=req.max_retry,
            add_grain=req.add_grain,
            publish_wechat=req.publish_wechat,
            user_id=int(user["id"]),
            enforce_balance=True,
            log_fn=lambda msg: _append_task_log(task_id, msg),
        )

    task_id = _start_background_task(
        "generate",
        worker,
        owner_user_id=int(user["id"]),
        owner_username=user["username"],
    )
    return {"task_id": task_id, "status": "running"}


@app.post("/api/scene-swap")
async def api_scene_swap(
    subjects: List[UploadFile] = File(...),
    swap_mode: str = Form("bg_only"),
    background: Optional[UploadFile] = File(default=None),
    outfit: Optional[UploadFile] = File(default=None),
    outfit_prompt: str = Form(""),
    extract_clean_bg: bool = Form(True),
    remove_stickers: bool = Form(True),
    extra_instruction: str = Form(""),
    image_model: str = Form(""),
    llm_model: str = Form(""),
    enable_qa: bool = Form(True),
    qa_min_score: int = Form(7),
    max_retry: int = Form(1),
    add_grain: bool = Form(True),
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    mode = (swap_mode or "bg_only").strip()
    if mode not in {"bg_only", "outfit_only", "both"}:
        raise HTTPException(status_code=400, detail="替换模式仅支持 bg_only（仅换背景）、outfit_only（人不变换穿搭）或 both（换穿搭+换背景）")
    if not subjects or len(subjects) > 8:
        raise HTTPException(status_code=400, detail="每次请上传 1~8 张待处理的人物原图")

    bg_bytes = await background.read() if background is not None else b""
    outfit_bytes = await outfit.read() if outfit is not None else b""

    if mode in {"bg_only", "both"} and not bg_bytes:
        raise HTTPException(status_code=400, detail="当前模式需要上传 1 张目标新背景图")
    if mode in {"outfit_only", "both"} and not outfit_bytes and not outfit_prompt.strip():
        raise HTTPException(status_code=400, detail="当前模式请至少上传穿搭参考图或填写目标穿搭文字描述")

    _preflight_balance_check(
        user_id=int(user["id"]),
        image_model=image_model,
        llm_model=llm_model,
        check_llm=enable_qa,
    )

    stage_dir = OUTPUT_ROOT / "_swap_uploads" / uuid.uuid4().hex[:10]
    stage_dir.mkdir(parents=True, exist_ok=True)

    bg_path: Optional[Path] = None
    if bg_bytes:
        bg_ext = Path((background.filename if background else "") or "bg.jpg").suffix.lower() or ".jpg"
        bg_path = stage_dir / f"target_bg{bg_ext}"
        bg_path.write_bytes(bg_bytes)

    outfit_path: Optional[Path] = None
    if outfit_bytes:
        of_ext = Path((outfit.filename if outfit else "") or "outfit.jpg").suffix.lower() or ".jpg"
        outfit_path = stage_dir / f"target_outfit{of_ext}"
        outfit_path.write_bytes(outfit_bytes)

    subj_paths: List[Path] = []
    for idx, f in enumerate(subjects, 1):
        raw = await f.read()
        if not raw:
            continue
        ext = Path(f.filename or "subj.jpg").suffix.lower() or ".jpg"
        p = stage_dir / f"subj_{idx:02d}{ext}"
        p.write_bytes(raw)
        subj_paths.append(p)

    if not subj_paths:
        raise HTTPException(status_code=400, detail="上传的人物图均为空文件")

    def worker(task_id: str) -> Dict[str, Any]:
        return run_scene_swap(
            subject_paths=subj_paths,
            background_path=bg_path,
            outfit_path=outfit_path,
            outfit_prompt=outfit_prompt,
            swap_mode=mode,
            extract_clean_bg=extract_clean_bg,
            remove_stickers=remove_stickers,
            extra_instruction=extra_instruction,
            image_model=image_model.strip(),
            llm_model=llm_model.strip(),
            enable_qa=enable_qa,
            qa_min_score=max(1, min(10, int(qa_min_score))),
            max_retry=max(0, min(3, int(max_retry))),
            add_grain=add_grain,
            user_id=int(user["id"]),
            enforce_balance=True,
            log_fn=lambda msg: _append_task_log(task_id, msg),
        )

    task_id = _start_background_task(
        "scene_swap",
        worker,
        owner_user_id=int(user["id"]),
        owner_username=user["username"],
    )
    return {"task_id": task_id, "status": "running"}


@app.get("/api/tasks/latest")
def api_latest_task(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    with TASKS_LOCK:
        tid = LATEST_TASK_BY_USER.get(int(user["id"]))
        if tid and tid in TASKS:
            return {"task": TASKS[tid]}
        if user.get("role") == "superadmin" and TASKS:
            last_key = list(TASKS.keys())[-1]
            return {"task": TASKS[last_key]}
        return {"task": None}


@app.get("/api/tasks/{task_id}")
def api_get_task(task_id: str, user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if user.get("role") != "superadmin" and task.get("owner_user_id") != int(user["id"]):
            raise HTTPException(status_code=403, detail="无权查看其他用户的任务")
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
def api_history(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    owners = get_run_owners()
    is_admin = user.get("role") == "superadmin"
    uid = int(user["id"])

    runs: List[Dict[str, Any]] = []
    dirs = [d for d in OUTPUT_ROOT.iterdir() if d.is_dir() and d.name not in {"fused_template_preview", "_swap_uploads"}]
    dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)

    for d in dirs:
        owner_info = owners.get(d.name)
        if not is_admin:
            if not owner_info or int(owner_info["user_id"]) != uid:
                continue

        img_files = sorted(
            [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"} and not p.name.startswith("tmp_")]
        )
        if not img_files:
            continue

        report_file = d / "report.json"
        post_info = _parse_post_txt(d / "post.txt")
        qa_map: Dict[str, Any] = {}
        run_usage: Dict[str, Any] = {}
        group_name = post_info["anchor_group"]
        if report_file.exists():
            try:
                report_data = json.loads(report_file.read_text(encoding="utf-8"))
                plan = report_data.get("plan", {})
                run_usage = report_data.get("usage", {}) or {}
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
            "owner_user_id": owner_info["user_id"] if owner_info else None,
            "owner_username": owner_info["username"] if owner_info else "",
            "anchor_group_name": group_name,
            "output_dir": str(d),
            "title": post_info["title"] or d.name,
            "caption": post_info["caption"],
            "outfit": post_info["outfit"],
            "post_text": post_info["raw_text"],
            "usage": run_usage,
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
def api_open_folder(
    req: OpenFolderRequest,
    _admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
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
def api_publish_wechat(run_id: str, user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    if user.get("role") != "superadmin":
        owners = get_run_owners()
        owner_info = owners.get(run_id)
        if not owner_info or int(owner_info["user_id"]) != int(user["id"]):
            raise HTTPException(status_code=403, detail="无权发布其他用户的作品")

    target_dir = (OUTPUT_ROOT / run_id).resolve()
    if not target_dir.is_relative_to(OUTPUT_ROOT.resolve()) or not target_dir.is_dir():
        raise HTTPException(status_code=404, detail="找不到该生成批次目录")

    load_dotenv(ENV_PATH, override=True)
    publisher = WeChatDraftPublisher()
    if not publisher.is_configured:
        raise HTTPException(status_code=400, detail="请联系管理员在「系统配置」中填写微信公众号 AppID 和 AppSecret")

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
def api_list_anchor_groups(_user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    return {
        "active_group": get_active_group_id(),
        "groups": list_groups(),
    }


@app.post("/api/anchor-groups")
def api_create_anchor_group(
    req: CreateGroupRequest,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    if req.auto_generate:
        _preflight_balance_check(int(user["id"]), check_llm=False)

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
            lambda tid: {
                "group_id": gid,
                "anchor_dir": str(
                    init_group_anchors(
                        gid,
                        force=True,
                        user_id=int(user["id"]),
                        enforce_balance=True,
                        log_fn=lambda m: _append_task_log(tid, m),
                    )
                ),
            },
            owner_user_id=int(user["id"]),
            owner_username=user["username"],
        )
    return {"group": grp, "task_id": task_id}


@app.put("/api/anchor-groups/{group_id}")
def api_update_anchor_group(
    group_id: str,
    req: UpdateGroupRequest,
    _user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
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
def api_activate_anchor_group(
    group_id: str,
    _user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    try:
        gid = set_active_group_id(group_id)
        return {"active_group": gid, "group": get_group(gid)}
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/anchor-groups/{group_id}")
def api_delete_anchor_group(
    group_id: str,
    _user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    try:
        delete_group(group_id)
        return {"deleted": group_id, "active_group": get_active_group_id()}
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/anchor-groups/{group_id}/upload/{filename}")
async def api_upload_group_anchor(
    group_id: str,
    filename: str,
    file: UploadFile = File(...),
    _user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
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
async def api_rebuild_group_anchors(
    group_id: str,
    files: List[UploadFile] = File(default=[]),
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    _preflight_balance_check(int(user["id"]), check_llm=False)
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
            user_id=int(user["id"]),
            enforce_balance=True,
            log_fn=lambda msg: _append_task_log(task_id, msg),
        )
        return {"group_id": group_id, "anchor_dir": str(out)}

    task_id = _start_background_task(
        "rebuild_anchors",
        worker,
        owner_user_id=int(user["id"]),
        owner_username=user["username"],
    )
    return {"task_id": task_id, "status": "running"}


@app.get("/api/anchors")
def api_get_anchors(_user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    grp = get_group()
    return {"anchor_dir": grp["group_dir"], "anchors": grp["anchors"], "group_id": grp["group_id"]}


@app.get("/api/persona")
def api_get_persona(_user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    return get_group()["persona"]


@app.put("/api/persona")
def api_update_persona(
    payload: Dict[str, Any],
    _user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    grp = update_group(get_active_group_id(), persona=payload)
    return {"saved": True, "group": grp}


# ================= 工作台默认参数 / 定时任务 / 系统配置 API =================

@app.get("/api/studio-defaults")
def api_studio_defaults(_user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    env = _read_env_dict()
    return {
        "ark_image_model": env.get("ARK_IMAGE_MODEL", "doubao-seedream-4-0-20260415"),
        "ark_llm_model": env.get("ARK_LLM_MODEL", "doubao-seed-2-1-lite-260915"),
        "daily_image_count": int(env.get("DAILY_IMAGE_COUNT", "4") or 4),
        "qa_min_score": int(env.get("QA_MIN_SCORE", "7") or 7),
        "max_retry_per_image": int(env.get("MAX_RETRY_PER_IMAGE", "2") or 2),
        "add_subtle_grain": env.get("ADD_SUBTLE_GRAIN", "true").lower() == "true",
    }


@app.get("/api/scheduler")
def api_get_scheduler(_admin: Dict[str, Any] = Depends(require_superadmin)) -> Dict[str, Any]:
    return _load_scheduler_state()


@app.put("/api/scheduler")
def api_update_scheduler(
    req: SchedulerConfig,
    _admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
    state = _load_scheduler_state()
    data = req.model_dump()
    if not data["last_run_date"]:
        data["last_run_date"] = state.get("last_run_date", "")
    _save_scheduler_state(data)
    return data


@app.get("/api/config")
def api_get_config(_admin: Dict[str, Any] = Depends(require_superadmin)) -> Dict[str, Any]:
    env = _read_env_dict()
    api_key = env.get("ARK_API_KEY", "")
    wechat_secret = env.get("WECHAT_APP_SECRET", "")
    alipay_st = get_alipay_public_status()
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
        "alipay_mode": alipay_st["mode"],
        "alipay_app_id": alipay_st["app_id"],
        "alipay_gateway": alipay_st["gateway"],
        "alipay_notify_url": alipay_st["notify_url"],
        "alipay_return_url": alipay_st["return_url"],
        "alipay_allow_mock": alipay_st["allow_mock"],
        "alipay_private_key_set": alipay_st["private_key_set"],
        "alipay_public_key_set": alipay_st["public_key_set"],
        "alipay_configured": alipay_st["configured"],
    }


@app.put("/api/config")
def api_update_config(
    req: EnvConfigUpdate,
    admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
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
    if req.alipay_mode is not None:
        updates["ALIPAY_MODE"] = req.alipay_mode.strip()
    if req.alipay_app_id is not None:
        updates["ALIPAY_APP_ID"] = req.alipay_app_id.strip()
    if req.alipay_private_key is not None and req.alipay_private_key.strip():
        updates["ALIPAY_PRIVATE_KEY"] = req.alipay_private_key.strip()
    if req.alipay_public_key is not None and req.alipay_public_key.strip():
        updates["ALIPAY_PUBLIC_KEY"] = req.alipay_public_key.strip()
    if req.alipay_gateway is not None:
        updates["ALIPAY_GATEWAY"] = req.alipay_gateway.strip()
    if req.alipay_notify_url is not None:
        updates["ALIPAY_NOTIFY_URL"] = req.alipay_notify_url.strip()
    if req.alipay_return_url is not None:
        updates["ALIPAY_RETURN_URL"] = req.alipay_return_url.strip()
    if req.alipay_allow_mock is not None:
        updates["ALIPAY_ALLOW_MOCK"] = "true" if req.alipay_allow_mock else "false"

    if updates:
        _update_env_file(updates)
    return api_get_config(admin)


# ================= 模型列表、定价与 Token 用量统计 API =================

@app.get("/api/models")
def api_get_models(
    refresh: bool = False,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    env = _read_env_dict()
    default_img = env.get("ARK_IMAGE_MODEL", "doubao-seedream-4-0-20260415")
    default_llm = env.get("ARK_LLM_MODEL", "doubao-seed-2-1-lite-260915")

    if refresh or MODEL_CACHE["data"] is None:
        try:
            client = ArkClient(
                api_key=env.get("ARK_API_KEY", ""),
                base_url=env.get("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3"),
            )
            MODEL_CACHE["data"] = client.list_remote_models()
        except Exception:
            MODEL_CACHE["data"] = {
                "image_models": list(DEFAULT_IMAGE_MODELS),
                "llm_models": list(DEFAULT_LLM_MODELS),
            }

    pricing_map = {p["model_id"]: p for p in list_model_pricing()}
    is_admin = user.get("role") == "superadmin"

    def enrich_list(items: List[Dict[str, Any]], m_type: str, default_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        combined = list(items)
        if default_id and not any(x.get("id") == default_id for x in combined):
            combined.insert(0, {"id": default_id, "label": f"当前配置 ({default_id})", "price_note": ""})
        for p in pricing_map.values():
            if p["model_type"] == m_type and p["model_id"] not in {x.get("id") for x in combined}:
                combined.append({"id": p["model_id"], "label": p["display_name"], "price_note": ""})

        for m in combined:
            mid = m.get("id", "")
            if not mid or mid in seen:
                continue
            seen.add(mid)
            if mid not in pricing_map:
                ensure_model_pricing_exists(mid, m_type, m.get("label", mid))
                pricing_map[mid] = next((x for x in list_model_pricing() if x["model_id"] == mid), {})
            p = pricing_map.get(mid, {})
            enabled = bool(p.get("enabled", True))
            if not enabled and not is_admin:
                continue
            entry = dict(m)
            entry["billing_mode"] = p.get("billing_mode", "per_image" if m_type == "image" else "token")
            entry["price_per_image_cny"] = float(p.get("price_per_image_cny", 0.0))
            entry["price_per_1k_input_cny"] = float(p.get("price_per_1k_input_cny", 0.0))
            entry["price_per_1k_output_cny"] = float(p.get("price_per_1k_output_cny", 0.0))
            entry["enabled"] = enabled
            entry["price_note"] = _format_price_note(entry) + ("" if enabled else " [已停用]")
            out.append(entry)
        return out

    return {
        "default_image_model": default_img,
        "default_llm_model": default_llm,
        "image_models": enrich_list(MODEL_CACHE["data"].get("image_models", []), "image", default_img),
        "llm_models": enrich_list(MODEL_CACHE["data"].get("llm_models", []), "llm", default_llm),
    }


@app.get("/api/pricing")
def api_get_pricing(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    rows = list_model_pricing()
    if user.get("role") != "superadmin":
        rows = [r for r in rows if r.get("enabled")]
    return {"models": rows}


@app.get("/api/usage")
def api_get_usage(
    range_type: str = "all",
    model: str = "",
    date: str = "",
    month: str = "",
    user_id: Optional[int] = None,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    target_uid = user_id if user.get("role") == "superadmin" else int(user["id"])
    return get_usage_summary(
        range_type=range_type,
        model_filter=model,
        date_str=date,
        month_str=month,
        user_id=target_uid,
    )


@app.delete("/api/usage")
def api_clear_usage(
    user_id: Optional[int] = None,
    _admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
    clear_usage_logs(user_id=user_id)
    return {"cleared": True}


# ================= 钱包与支付宝充值 API =================

@app.get("/api/wallet")
def api_get_wallet(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    uid = int(user["id"])
    return {
        "user": user,
        "recharge_orders": list_recharge_orders(user_id=uid, limit=30),
        "transactions": list_balance_transactions(user_id=uid, limit=50),
        "alipay_status": get_alipay_public_status(),
    }


@app.get("/api/wallet/statement")
def api_wallet_statement(
    tx_type: str = "",
    start_date: str = "",
    end_date: str = "",
    keyword: str = "",
    user_id: Optional[int] = None,
    limit: int = 200,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    target_uid = user_id if user.get("role") == "superadmin" else int(user["id"])
    return query_balance_transactions(
        user_id=target_uid,
        tx_type=tx_type,
        start_date=start_date,
        end_date=end_date,
        keyword=keyword,
        limit=max(1, min(1000, int(limit))),
    )


@app.get("/api/wallet/statement/export")
def api_wallet_statement_export(
    tx_type: str = "",
    start_date: str = "",
    end_date: str = "",
    keyword: str = "",
    user_id: Optional[int] = None,
    user: Dict[str, Any] = Depends(require_user),
) -> StreamingResponse:
    target_uid = user_id if user.get("role") == "superadmin" else int(user["id"])
    data = query_balance_transactions(
        user_id=target_uid,
        tx_type=tx_type,
        start_date=start_date,
        end_date=end_date,
        keyword=keyword,
        limit=2000,
    )
    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM 方便 Excel 直接打开不乱码
    writer = csv.writer(buf)
    writer.writerow(["时间", "用户名", "账单类型", "关联单号/批次", "账单摘要", "变动金额(元)", "变动后余额(元)"])
    type_names = {"recharge": "支付宝充值", "consume": "模型扣费", "admin_adjust": "管理员调账"}
    for t in data["transactions"]:
        writer.writerow([
            t.get("created_at", ""),
            t.get("username", ""),
            type_names.get(t.get("tx_type", ""), t.get("tx_type", "")),
            t.get("ref_id", ""),
            t.get("description", ""),
            f"{float(t.get('amount_cny', 0.0)):.4f}",
            f"{float(t.get('balance_after_cny', 0.0)):.4f}",
        ])
    buf.seek(0)
    filename = f"billing_statement_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/recharge/create")
def api_recharge_create(
    req: RechargeCreateRequest,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    uid = int(user["id"])
    mock = is_mock_mode()
    channel = "alipay_sandbox_mock" if mock else "alipay_page"
    try:
        order = create_recharge_order(user_id=uid, amount_cny=req.amount_cny, channel=channel)
        if mock:
            pay_url = f"#mock-pay:{order['out_trade_no']}"
            update_recharge_pay_url(order["out_trade_no"], pay_url)
            order["pay_url"] = pay_url
        else:
            pay_url = build_page_pay_url(
                out_trade_no=order["out_trade_no"],
                amount_cny=order["amount_cny"],
                subject=f"MuseStudio 账户余额充值 ({user['username']})",
            )
            update_recharge_pay_url(order["out_trade_no"], pay_url)
            order["pay_url"] = pay_url
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {
        "order": order,
        "mode": get_alipay_public_status()["mode"],
        "is_mock": mock,
        "pay_url": order["pay_url"],
    }


@app.get("/api/recharge/orders/{out_trade_no}/status")
def api_recharge_status(
    out_trade_no: str,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    order = get_recharge_order(out_trade_no)
    if not order:
        raise HTTPException(status_code=404, detail="充值订单不存在")
    if user.get("role") != "superadmin" and int(order["user_id"]) != int(user["id"]):
        raise HTTPException(status_code=403, detail="无权查询他人订单")

    if order["status"] == "pending" and order["channel"] == "alipay_page":
        try:
            q = query_trade_status(out_trade_no)
            if q.get("paid"):
                res = complete_recharge_order(
                    out_trade_no=out_trade_no,
                    alipay_trade_no=q.get("trade_no", ""),
                    paid_amount_cny=float(q["total_amount"]) if q.get("total_amount") else None,
                )
                return res
        except Exception:
            pass

    return {"order": order, "already_paid": order["status"] == "paid", "balance_cny": user["balance_cny"]}


@app.post("/api/recharge/mock-pay/{out_trade_no}")
def api_recharge_mock_pay(
    out_trade_no: str,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    if not is_mock_mode():
        raise HTTPException(status_code=403, detail="当前已启用真实支付宝模式，禁止使用测试模拟支付")
    order = get_recharge_order(out_trade_no)
    if not order:
        raise HTTPException(status_code=404, detail="充值订单不存在")
    if user.get("role") != "superadmin" and int(order["user_id"]) != int(user["id"]):
        raise HTTPException(status_code=403, detail="无权操作他人订单")
    try:
        return complete_recharge_order(out_trade_no=out_trade_no)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/recharge/orders/{out_trade_no}/cancel")
def api_recharge_cancel(
    out_trade_no: str,
    user: Dict[str, Any] = Depends(require_user),
) -> Dict[str, Any]:
    order = get_recharge_order(out_trade_no)
    if not order:
        raise HTTPException(status_code=404, detail="充值订单不存在")
    if user.get("role") != "superadmin" and int(order["user_id"]) != int(user["id"]):
        raise HTTPException(status_code=403, detail="无权操作他人订单")
    try:
        updated = cancel_recharge_order(out_trade_no)
        return {"order": updated}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/alipay/notify")
async def api_alipay_notify(request: Request) -> PlainTextResponse:
    """支付宝异步回调验签接口（官方/沙箱网关服务器直接请求此接口）。"""
    load_dotenv(ENV_PATH, override=True)
    form = await request.form()
    params: Dict[str, str] = {str(k): str(v) for k, v in form.items()}
    if not verify_notify_signature(params):
        return PlainTextResponse("failure", status_code=400)

    expected_app_id = os.getenv("ALIPAY_APP_ID", "").strip()
    if expected_app_id and params.get("app_id", "").strip() != expected_app_id:
        return PlainTextResponse("failure", status_code=400)

    trade_status = params.get("trade_status", "").strip()
    if trade_status not in {"TRADE_SUCCESS", "TRADE_FINISHED"}:
        return PlainTextResponse("success")

    out_trade_no = params.get("out_trade_no", "").strip()
    trade_no = params.get("trade_no", "").strip()
    total_amount_raw = params.get("total_amount", "").strip()
    if not out_trade_no:
        return PlainTextResponse("failure", status_code=400)

    try:
        paid_amt = float(total_amount_raw) if total_amount_raw else None
        complete_recharge_order(out_trade_no=out_trade_no, alipay_trade_no=trade_no, paid_amount_cny=paid_amt)
        return PlainTextResponse("success")
    except Exception:
        return PlainTextResponse("failure", status_code=400)


@app.get("/api/alipay/return")
def api_alipay_return() -> RedirectResponse:
    return RedirectResponse(url="/#wallet")


# ================= 超级管理员控制台 API =================

@app.get("/api/admin/overview")
def api_admin_overview(_admin: Dict[str, Any] = Depends(require_superadmin)) -> Dict[str, Any]:
    return get_admin_overview()


@app.get("/api/admin/users")
def api_admin_users(_admin: Dict[str, Any] = Depends(require_superadmin)) -> Dict[str, Any]:
    return {"users": list_users_with_stats()}


@app.post("/api/admin/users")
def api_admin_create_user(
    req: AdminCreateUserRequest,
    _admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
    uname = req.username.strip()
    if not USERNAME_RE.match(uname):
        raise HTTPException(status_code=400, detail="用户名需为 3~32 位字母、数字、下划线或连字符")
    try:
        u = create_user(
            username=uname,
            password=req.password,
            display_name=req.display_name,
            role=req.role,
            initial_balance_cny=req.initial_balance_cny,
        )
        return {"user": u}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/admin/users/{user_id}/adjust-balance")
def api_admin_adjust_balance(
    user_id: int,
    req: AdminAdjustBalanceRequest,
    _admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
    try:
        u = admin_adjust_balance(user_id=user_id, delta_cny=req.delta_cny, note=req.note)
        return {"user": u}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.patch("/api/admin/users/{user_id}")
def api_admin_update_user(
    user_id: int,
    req: AdminUpdateUserStatusRequest,
    admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
    if req.is_active is False and int(admin["id"]) == int(user_id):
        raise HTTPException(status_code=400, detail="不能禁用当前登录的超级管理员自身账号")
    if req.role and req.role != "superadmin" and int(admin["id"]) == int(user_id):
        raise HTTPException(status_code=400, detail="不能取消当前登录超级管理员自身权限")
    try:
        u = set_user_status(
            user_id=user_id,
            is_active=req.is_active,
            role=req.role,
            discount_rate=req.discount_rate,
        )
        return {"user": u}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/admin/users/{user_id}/reset-password")
def api_admin_reset_password(
    user_id: int,
    req: AdminResetPasswordRequest,
    _admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
    try:
        admin_reset_user_password(user_id=user_id, new_password=req.new_password)
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/admin/users/{user_id}/detail")
def api_admin_user_detail(
    user_id: int,
    _admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
    u = get_user_by_id(user_id)
    if not u:
        raise HTTPException(status_code=404, detail="用户不存在")
    return {
        "user": u,
        "usage_summary": get_usage_summary(range_type="all", user_id=user_id),
        "recharge_orders": list_recharge_orders(user_id=user_id, limit=50),
        "transactions": query_balance_transactions(user_id=user_id, limit=100)["transactions"],
    }


@app.get("/api/admin/pricing")
def api_admin_pricing(_admin: Dict[str, Any] = Depends(require_superadmin)) -> Dict[str, Any]:
    return {"models": list_model_pricing()}


@app.put("/api/admin/pricing/{model_id}")
def api_admin_upsert_pricing(
    model_id: str,
    req: AdminPricingUpdateRequest,
    _admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
    try:
        pricing = upsert_model_pricing(
            model_id=model_id,
            model_type=req.model_type,
            display_name=req.display_name or model_id,
            billing_mode=req.billing_mode,
            price_per_image_cny=req.price_per_image_cny,
            price_per_1k_input_cny=req.price_per_1k_input_cny,
            price_per_1k_output_cny=req.price_per_1k_output_cny,
            enabled=req.enabled,
        )
        return {"model": pricing}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/admin/recharges")
def api_admin_recharges(_admin: Dict[str, Any] = Depends(require_superadmin)) -> Dict[str, Any]:
    return {
        "orders": list_recharge_orders(user_id=None, limit=80),
        "transactions": list_balance_transactions(user_id=None, limit=80),
    }


@app.post("/api/admin/recharges/{out_trade_no}/confirm")
def api_admin_confirm_recharge(
    out_trade_no: str,
    _admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
    try:
        return complete_recharge_order(out_trade_no=out_trade_no, alipay_trade_no="ADMIN_CONFIRM")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/admin/recharges/{out_trade_no}/close")
def api_admin_close_recharge(
    out_trade_no: str,
    _admin: Dict[str, Any] = Depends(require_superadmin),
) -> Dict[str, Any]:
    try:
        return {"order": cancel_recharge_order(out_trade_no)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
