"""
轻量级 SQLite 数据库与多租户账户 / 模型计费 / 支付宝充值 / 余额扣费账本模块。

金额统一以整数 micro-CNY（1 元 = 1_000_000 micro-CNY）进行精确记账，避免浮点误差。
数据库文件默认位于 `data/muse_studio.db`（已被 .gitignore 忽略）。
"""

import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "muse_studio.db"
MICRO_PER_CNY = 1_000_000
DB_LOCK = threading.RLock()

# 默认预设模型及参考费率（超级管理员可在后台随时修改或新增）
SEED_MODEL_PRICING: List[Dict[str, Any]] = [
    {
        "model_id": "doubao-seedream-4-0-20260415",
        "model_type": "image",
        "display_name": "Doubao-Seedream-4.0 (200张免费额度)",
        "billing_mode": "per_image",
        "price_per_image_cny": 0.20,
        "price_per_1k_input_cny": 0.0,
        "price_per_1k_output_cny": 0.0,
        "enabled": 1,
    },
    {
        "model_id": "doubao-seedream-5-5-261028",
        "model_type": "image",
        "display_name": "Doubao-Seedream-5.5 (旗舰画质)",
        "billing_mode": "per_image",
        "price_per_image_cny": 0.28,
        "price_per_1k_input_cny": 0.0,
        "price_per_1k_output_cny": 0.0,
        "enabled": 1,
    },
    {
        "model_id": "doubao-seedream-5-0-flash-260915",
        "model_type": "image",
        "display_name": "Doubao-Seedream-5.0-flash",
        "billing_mode": "per_image",
        "price_per_image_cny": 0.20,
        "price_per_1k_input_cny": 0.0,
        "price_per_1k_output_cny": 0.0,
        "enabled": 1,
    },
    {
        "model_id": "doubao-seedream-5-0-pro-260628",
        "model_type": "image",
        "display_name": "Doubao-Seedream-5.0-pro",
        "billing_mode": "per_image",
        "price_per_image_cny": 0.25,
        "price_per_1k_input_cny": 0.0,
        "price_per_1k_output_cny": 0.0,
        "enabled": 1,
    },
    {
        "model_id": "doubao-seed-2-1-lite-260915",
        "model_type": "llm",
        "display_name": "Doubao-Seed-2.1-lite (50万免费Tokens)",
        "billing_mode": "token",
        "price_per_image_cny": 0.0,
        "price_per_1k_input_cny": 0.0008,
        "price_per_1k_output_cny": 0.0024,
        "enabled": 1,
    },
    {
        "model_id": "doubao-seed-2-1-pro-260915",
        "model_type": "llm",
        "display_name": "Doubao-Seed-2.1-pro (50万免费Tokens)",
        "billing_mode": "token",
        "price_per_image_cny": 0.0,
        "price_per_1k_input_cny": 0.0060,
        "price_per_1k_output_cny": 0.0180,
        "enabled": 1,
    },
    {
        "model_id": "doubao-seed-2-0-lite-260428",
        "model_type": "llm",
        "display_name": "Doubao-Seed-2.0-lite",
        "billing_mode": "token",
        "price_per_image_cny": 0.0,
        "price_per_1k_input_cny": 0.0006,
        "price_per_1k_output_cny": 0.0018,
        "enabled": 1,
    },
    {
        "model_id": "doubao-seed-2-0-mini-260428",
        "model_type": "llm",
        "display_name": "Doubao-Seed-2.0-mini",
        "billing_mode": "token",
        "price_per_image_cny": 0.0,
        "price_per_1k_input_cny": 0.0002,
        "price_per_1k_output_cny": 0.0008,
        "enabled": 1,
    },
]


class InsufficientBalanceError(RuntimeError):
    """用户账户余额不足或账号不可用时抛出。"""


def cny_to_micro(val: float) -> int:
    return int(round(float(val or 0.0) * MICRO_PER_CNY))


def micro_to_cny(val: int, digits: int = 4) -> float:
    return round(int(val or 0) / MICRO_PER_CNY, digits)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt, hex_digest = stored.split("$", 2)
        if scheme != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
        return hmac.compare_digest(dk.hex(), hex_digest)
    except Exception:
        return False


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=30000;")
    try:
        yield conn
    finally:
        conn.close()


def _user_row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    d = dict(row)
    d.pop("password_hash", None)
    bal = int(d.get("balance_micro", 0))
    rech = int(d.get("total_recharged_micro", 0))
    spent = int(d.get("total_spent_micro", 0))
    d["balance_cny"] = micro_to_cny(bal, 4)
    d["total_recharged_cny"] = micro_to_cny(rech, 4)
    d["total_spent_cny"] = micro_to_cny(spent, 4)
    d["discount_rate"] = round(float(d.get("discount_rate", 1.0) if d.get("discount_rate") is not None else 1.0), 4)
    d["is_active"] = bool(d.get("is_active", 1))
    return d


def init_db() -> None:
    """初始化 SQLite 表结构，并写入默认模型定价与初始超级管理员账号。"""
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        username TEXT UNIQUE NOT NULL,
                        display_name TEXT NOT NULL,
                        password_hash TEXT NOT NULL,
                        role TEXT NOT NULL DEFAULT 'user',
                        balance_micro INTEGER NOT NULL DEFAULT 0,
                        total_recharged_micro INTEGER NOT NULL DEFAULT 0,
                        total_spent_micro INTEGER NOT NULL DEFAULT 0,
                        discount_rate REAL NOT NULL DEFAULT 1.0,
                        is_active INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        last_login_at TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
                if "discount_rate" not in cols:
                    conn.execute("ALTER TABLE users ADD COLUMN discount_rate REAL NOT NULL DEFAULT 1.0;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        token TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS model_pricing (
                        model_id TEXT PRIMARY KEY,
                        model_type TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        billing_mode TEXT NOT NULL DEFAULT 'token',
                        price_per_image_cny REAL NOT NULL DEFAULT 0.0,
                        price_per_1k_input_cny REAL NOT NULL DEFAULT 0.0,
                        price_per_1k_output_cny REAL NOT NULL DEFAULT 0.0,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS usage_logs (
                        id TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id),
                        timestamp TEXT NOT NULL,
                        date TEXT NOT NULL,
                        month TEXT NOT NULL,
                        run_id TEXT NOT NULL DEFAULT '',
                        anchor_group TEXT NOT NULL DEFAULT '',
                        action TEXT NOT NULL,
                        model TEXT NOT NULL,
                        model_type TEXT NOT NULL,
                        prompt_tokens INTEGER NOT NULL DEFAULT 0,
                        completion_tokens INTEGER NOT NULL DEFAULT 0,
                        total_tokens INTEGER NOT NULL DEFAULT 0,
                        images_generated INTEGER NOT NULL DEFAULT 0,
                        cost_micro INTEGER NOT NULL DEFAULT 0,
                        cost_cny REAL NOT NULL DEFAULT 0.0,
                        duration_ms INTEGER NOT NULL DEFAULT 0
                    );
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_user_date ON usage_logs(user_id, date);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_user_month ON usage_logs(user_id, month);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_model ON usage_logs(model);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_run ON usage_logs(run_id);")

                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS recharge_orders (
                        out_trade_no TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id),
                        amount_cny REAL NOT NULL,
                        amount_micro INTEGER NOT NULL,
                        channel TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        alipay_trade_no TEXT NOT NULL DEFAULT '',
                        pay_url TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        paid_at TEXT NOT NULL DEFAULT '',
                        note TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS balance_transactions (
                        id TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id),
                        tx_type TEXT NOT NULL,
                        amount_micro INTEGER NOT NULL,
                        balance_after_micro INTEGER NOT NULL,
                        ref_id TEXT NOT NULL DEFAULT '',
                        description TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_user_time ON balance_transactions(user_id, created_at);")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_runs (
                        run_id TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id),
                        created_at TEXT NOT NULL
                    );
                    """
                )

                now = _now_iso()
                for m in SEED_MODEL_PRICING:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO model_pricing (
                            model_id, model_type, display_name, billing_mode,
                            price_per_image_cny, price_per_1k_input_cny, price_per_1k_output_cny,
                            enabled, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            m["model_id"],
                            m["model_type"],
                            m["display_name"],
                            m["billing_mode"],
                            float(m["price_per_image_cny"]),
                            float(m["price_per_1k_input_cny"]),
                            float(m["price_per_1k_output_cny"]),
                            int(m["enabled"]),
                            now,
                        ),
                    )

                admin_exists = conn.execute(
                    "SELECT id FROM users WHERE role = 'superadmin' LIMIT 1"
                ).fetchone()
                if not admin_exists:
                    admin_user = os.getenv("ADMIN_USERNAME", "admin").strip() or "admin"
                    admin_pwd = os.getenv("ADMIN_PASSWORD", "admin123456").strip() or "admin123456"
                    init_micro = cny_to_micro(100.0)
                    cur = conn.execute(
                        """
                        INSERT INTO users (
                            username, display_name, password_hash, role,
                            balance_micro, total_recharged_micro, total_spent_micro,
                            is_active, created_at
                        ) VALUES (?, ?, ?, 'superadmin', ?, ?, 0, 1, ?)
                        """,
                        (admin_user, "超级管理员", hash_password(admin_pwd), init_micro, init_micro, now),
                    )
                    admin_id = cur.lastrowid
                    conn.execute(
                        """
                        INSERT INTO balance_transactions (
                            id, user_id, tx_type, amount_micro, balance_after_micro,
                            ref_id, description, created_at
                        ) VALUES (?, ?, 'admin_adjust', ?, ?, 'INIT', ?, ?)
                        """,
                        (uuid.uuid4().hex[:16], admin_id, init_micro, init_micro, "系统初始化默认额度", now),
                    )

                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise


# ================= 用户与会话管理 =================

def get_default_admin_id() -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM users WHERE role = 'superadmin' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if row:
            return int(row["id"])
        row = conn.execute("SELECT id FROM users ORDER BY id ASC LIMIT 1").fetchone()
        if row:
            return int(row["id"])
    init_db()
    with get_conn() as conn:
        row = conn.execute("SELECT id FROM users ORDER BY id ASC LIMIT 1").fetchone()
        return int(row["id"])


def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
        return _user_row_to_dict(row)


def get_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
        return _user_row_to_dict(row)


def create_user(
    username: str,
    password: str,
    display_name: str = "",
    role: str = "user",
    initial_balance_cny: float = 0.0,
) -> Dict[str, Any]:
    uname = username.strip()
    if len(uname) < 3 or len(uname) > 32:
        raise ValueError("用户名长度需在 3~32 位之间")
    if len(password) < 6:
        raise ValueError("密码长度至少为 6 位")
    if role not in {"user", "superadmin"}:
        raise ValueError("无效的角色类型")

    dname = display_name.strip() or uname
    init_micro = max(0, cny_to_micro(initial_balance_cny))
    now = _now_iso()

    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute("SELECT id FROM users WHERE username = ?", (uname,)).fetchone()
                if existing:
                    raise ValueError(f"用户名 '{uname}' 已被注册")
                cur = conn.execute(
                    """
                    INSERT INTO users (
                        username, display_name, password_hash, role,
                        balance_micro, total_recharged_micro, total_spent_micro,
                        is_active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 1, ?)
                    """,
                    (uname, dname, hash_password(password), role, init_micro, init_micro, now),
                )
                uid = int(cur.lastrowid)
                if init_micro > 0:
                    conn.execute(
                        """
                        INSERT INTO balance_transactions (
                            id, user_id, tx_type, amount_micro, balance_after_micro,
                            ref_id, description, created_at
                        ) VALUES (?, ?, 'admin_adjust', ?, ?, 'INIT', ?, ?)
                        """,
                        (uuid.uuid4().hex[:16], uid, init_micro, init_micro, "管理员开户初始余额", now),
                    )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    return get_user_by_id(uid)  # type: ignore[return-value]


def authenticate_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    uname = username.strip()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
    if not row:
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    if not int(row["is_active"]):
        raise PermissionError("该账号已被管理员禁用，请联系超级管理员处理。")

    now = _now_iso()
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, int(row["id"])))
            conn.execute("COMMIT;")
    return get_user_by_id(int(row["id"]))


def update_user_password(user_id: int, old_password: str, new_password: str) -> None:
    if len(new_password) < 6:
        raise ValueError("新密码长度至少为 6 位")
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if not row:
                    raise ValueError("用户不存在")
                if not verify_password(old_password, row["password_hash"]):
                    raise ValueError("原密码不正确")
                conn.execute(
                    "UPDATE users SET password_hash = ? WHERE id = ?",
                    (hash_password(new_password), int(user_id)),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise


def update_user_profile(user_id: int, display_name: str) -> Dict[str, Any]:
    dname = display_name.strip()
    if not dname or len(dname) > 40:
        raise ValueError("显示名称不能为空且不超过 40 个字符")
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("UPDATE users SET display_name = ? WHERE id = ?", (dname, int(user_id)))
            conn.execute("COMMIT;")
    return get_user_by_id(user_id)  # type: ignore[return-value]


def admin_reset_user_password(user_id: int, new_password: str) -> None:
    if len(new_password) < 6:
        raise ValueError("新密码长度至少为 6 位")
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT id FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if not row:
                    raise ValueError("用户不存在")
                conn.execute(
                    "UPDATE users SET password_hash = ? WHERE id = ?",
                    (hash_password(new_password), int(user_id)),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise


def set_user_status(
    user_id: int,
    is_active: Optional[bool] = None,
    role: Optional[str] = None,
    discount_rate: Optional[float] = None,
) -> Dict[str, Any]:
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if not row:
                    raise ValueError("用户不存在")
                if is_active is not None:
                    conn.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if is_active else 0, int(user_id)))
                if role is not None:
                    if role not in {"user", "superadmin"}:
                        raise ValueError("无效的角色类型")
                    conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, int(user_id)))
                if discount_rate is not None:
                    rate = round(float(discount_rate), 4)
                    if rate < 0.0 or rate > 5.0:
                        raise ValueError("计费折扣倍率需在 0.0 ~ 5.0 之间")
                    conn.execute("UPDATE users SET discount_rate = ? WHERE id = ?", (rate, int(user_id)))
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
    return get_user_by_id(user_id)  # type: ignore[return-value]


def list_user_sessions(user_id: int, current_token: str = "") -> List[Dict[str, Any]]:
    now = _now_iso()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT token, created_at, expires_at
            FROM sessions
            WHERE user_id = ? AND expires_at > ?
            ORDER BY created_at DESC
            """,
            (int(user_id), now),
        ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        tok = str(r["token"])
        out.append({
            "token_preview": f"{tok[:6]}...{tok[-4:]}" if len(tok) > 12 else tok[:6],
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
            "is_current": bool(current_token and tok == current_token.strip()),
        })
    return out


def delete_other_sessions(user_id: int, keep_token: str) -> int:
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                "DELETE FROM sessions WHERE user_id = ? AND token != ?",
                (int(user_id), keep_token.strip()),
            )
            deleted = int(cur.rowcount or 0)
            conn.execute("COMMIT;")
    return deleted


def create_session(user_id: int, ttl_days: int = 7) -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now()
    expires = now + timedelta(days=ttl_days)
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, int(user_id), now.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds")),
            )
            conn.execute("COMMIT;")
    return token


def get_user_by_session(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    now = _now_iso()
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT u.*
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ? AND s.expires_at > ?
            """,
            (token.strip(), now),
        ).fetchone()
    return _user_row_to_dict(row)


def delete_session(token: str) -> None:
    if not token:
        return
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM sessions WHERE token = ?", (token.strip(),))
            conn.execute("COMMIT;")


def list_users_with_stats() -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT
                u.*,
                COALESCE(COUNT(l.id), 0) AS calls_count,
                COALESCE(SUM(l.images_generated), 0) AS images_generated,
                COALESCE(SUM(l.total_tokens), 0) AS total_tokens,
                COALESCE(SUM(l.cost_micro), 0) AS usage_cost_micro
            FROM users u
            LEFT JOIN usage_logs l ON l.user_id = u.id
            GROUP BY u.id
            ORDER BY (u.role = 'superadmin') DESC, u.id ASC
            """
        ).fetchall()
    result: List[Dict[str, Any]] = []
    for r in rows:
        item = _user_row_to_dict(r)
        if item is not None:
            item["usage_cost_cny"] = micro_to_cny(int(item.get("usage_cost_micro", 0)), 4)
            result.append(item)
    return result


# ================= 模型计费配置管理 =================

def list_model_pricing() -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM model_pricing ORDER BY (model_type = 'image') DESC, model_id ASC"
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["enabled"] = bool(d.get("enabled", 1))
        items.append(d)
    return items


def get_model_pricing(model_id: str, model_type: str = "") -> Dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM model_pricing WHERE model_id = ?", (model_id,)).fetchone()
        if not row and model_id:
            all_rows = conn.execute("SELECT * FROM model_pricing").fetchall()
            prefix = model_id.rsplit("-", 1)[0] if "-" in model_id else model_id
            for candidate in all_rows:
                if candidate["model_id"].startswith(prefix):
                    row = candidate
                    break
    if row:
        d = dict(row)
        d["enabled"] = bool(d.get("enabled", 1))
        return d

    is_img = model_type == "image" or "seedream" in model_id.lower()
    return {
        "model_id": model_id,
        "model_type": "image" if is_img else "llm",
        "display_name": model_id,
        "billing_mode": "per_image" if is_img else "token",
        "price_per_image_cny": 0.22 if is_img else 0.0,
        "price_per_1k_input_cny": 0.0 if is_img else 0.0010,
        "price_per_1k_output_cny": 0.0 if is_img else 0.0030,
        "enabled": True,
        "updated_at": _now_iso(),
    }


def ensure_model_pricing_exists(model_id: str, model_type: str, display_name: str = "") -> None:
    if not model_id:
        return
    is_img = model_type == "image"
    now = _now_iso()
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT OR IGNORE INTO model_pricing (
                    model_id, model_type, display_name, billing_mode,
                    price_per_image_cny, price_per_1k_input_cny, price_per_1k_output_cny,
                    enabled, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    model_id,
                    "image" if is_img else "llm",
                    display_name or model_id,
                    "per_image" if is_img else "token",
                    0.22 if is_img else 0.0,
                    0.0 if is_img else 0.0010,
                    0.0 if is_img else 0.0030,
                    now,
                ),
            )
            conn.execute("COMMIT;")


def upsert_model_pricing(
    model_id: str,
    model_type: str,
    display_name: str,
    billing_mode: str,
    price_per_image_cny: float,
    price_per_1k_input_cny: float,
    price_per_1k_output_cny: float,
    enabled: bool = True,
) -> Dict[str, Any]:
    mid = model_id.strip()
    if not mid:
        raise ValueError("模型 ID 不能为空")
    if model_type not in {"image", "llm"}:
        raise ValueError("model_type 仅支持 image 或 llm")
    if billing_mode not in {"per_image", "token", "hybrid"}:
        raise ValueError("billing_mode 仅支持 per_image、token 或 hybrid")

    now = _now_iso()
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO model_pricing (
                    model_id, model_type, display_name, billing_mode,
                    price_per_image_cny, price_per_1k_input_cny, price_per_1k_output_cny,
                    enabled, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model_id) DO UPDATE SET
                    model_type = excluded.model_type,
                    display_name = excluded.display_name,
                    billing_mode = excluded.billing_mode,
                    price_per_image_cny = excluded.price_per_image_cny,
                    price_per_1k_input_cny = excluded.price_per_1k_input_cny,
                    price_per_1k_output_cny = excluded.price_per_1k_output_cny,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    mid,
                    model_type,
                    display_name.strip() or mid,
                    billing_mode,
                    max(0.0, float(price_per_image_cny or 0.0)),
                    max(0.0, float(price_per_1k_input_cny or 0.0)),
                    max(0.0, float(price_per_1k_output_cny or 0.0)),
                    1 if enabled else 0,
                    now,
                ),
            )
            conn.execute("COMMIT;")
    return get_model_pricing(mid, model_type)


# ================= 费用计算、余额检查与原子扣费 =================

def calculate_cost_micro(
    model_id: str,
    model_type: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    images_generated: int = 0,
    discount_rate: float = 1.0,
) -> int:
    pricing = get_model_pricing(model_id, model_type)
    mode = pricing.get("billing_mode", "per_image" if model_type == "image" else "token")
    per_img = float(pricing.get("price_per_image_cny", 0.0))
    in_rate = float(pricing.get("price_per_1k_input_cny", 0.0))
    out_rate = float(pricing.get("price_per_1k_output_cny", 0.0))

    total_cny = 0.0
    if mode in {"per_image", "hybrid"}:
        total_cny += max(0, int(images_generated)) * per_img

    if mode in {"token", "hybrid"}:
        if prompt_tokens or completion_tokens:
            total_cny += (max(0, int(prompt_tokens)) / 1000.0) * in_rate + (
                max(0, int(completion_tokens)) / 1000.0
            ) * out_rate
        else:
            total_cny += (max(0, int(total_tokens)) / 1000.0) * in_rate

    rate = max(0.0, float(discount_rate))
    return max(0, cny_to_micro(total_cny * rate))


def estimate_min_call_cost_micro(
    model_id: str,
    model_type: str,
    discount_rate: float = 1.0,
) -> int:
    pricing = get_model_pricing(model_id, model_type)
    if not pricing.get("enabled", True):
        raise ValueError(f"模型 {model_id} 已被超级管理员停用，请切换其他可用模型。")

    rate = max(0.0, float(discount_rate))
    if rate == 0.0:
        return 0

    mode = pricing.get("billing_mode", "per_image" if model_type == "image" else "token")
    est = 0.0
    if mode in {"per_image", "hybrid"}:
        est += float(pricing.get("price_per_image_cny", 0.0))
    if mode in {"token", "hybrid"}:
        est += float(pricing.get("price_per_1k_input_cny", 0.0)) + float(pricing.get("price_per_1k_output_cny", 0.0))
    return max(1, cny_to_micro(est * rate))


def check_user_balance(user_id: int, required_micro: int = 1) -> Dict[str, Any]:
    user = get_user_by_id(user_id)
    if not user:
        raise InsufficientBalanceError("当前登录用户不存在，请重新登录。")
    if not user["is_active"]:
        raise InsufficientBalanceError("账号已被禁用，请联系管理员。")
    req = max(0, int(required_micro))
    if req == 0:
        return user
    bal_micro = int(user["balance_micro"])
    if bal_micro <= 0 or bal_micro < req:
        raise InsufficientBalanceError(
            f"账户余额不足（当前余额 ¥{user['balance_cny']:.4f}），请先充值后再使用！"
        )
    return user


def record_usage_and_deduct(
    action: str,
    model: str,
    model_type: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    images_generated: int = 0,
    duration_ms: int = 0,
    run_id: str = "",
    anchor_group: str = "",
    user_id: Optional[int] = None,
    enforce_deduct: bool = True,
) -> Dict[str, Any]:
    """记录用量并在同一事务中按用户独立折扣率从账户余额扣减对应费用。"""
    target_uid = int(user_id) if user_id is not None else get_default_admin_id()
    now = datetime.now()
    now_iso = now.isoformat(timespec="seconds")
    p_tok = int(prompt_tokens or 0)
    c_tok = int(completion_tokens or 0)
    t_tok = int(total_tokens or (p_tok + c_tok))
    imgs = int(images_generated or 0)
    entry_id = uuid.uuid4().hex[:12]

    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                user_row = conn.execute(
                    "SELECT balance_micro, discount_rate FROM users WHERE id = ?", (target_uid,)
                ).fetchone()
                if not user_row:
                    raise ValueError(f"用户 ID={target_uid} 不存在")
                cur_bal = int(user_row["balance_micro"])
                discount_rate = float(user_row["discount_rate"] if user_row["discount_rate"] is not None else 1.0)
                cost_micro = calculate_cost_micro(
                    model, model_type, p_tok, c_tok, t_tok, imgs, discount_rate=discount_rate
                )
                cost_cny = micro_to_cny(cost_micro, 6)

                if enforce_deduct and cost_micro > 0:
                    deducted = min(cur_bal, cost_micro)
                    new_bal = max(0, cur_bal - cost_micro)
                    conn.execute(
                        """
                        UPDATE users
                        SET balance_micro = ?, total_spent_micro = total_spent_micro + ?
                        WHERE id = ?
                        """,
                        (new_bal, cost_micro, target_uid),
                    )
                    rate_tag = f", {discount_rate:g}折" if abs(discount_rate - 1.0) > 1e-6 else ""
                    conn.execute(
                        """
                        INSERT INTO balance_transactions (
                            id, user_id, tx_type, amount_micro, balance_after_micro,
                            ref_id, description, created_at
                        ) VALUES (?, ?, 'consume', ?, ?, ?, ?, ?)
                        """,
                        (
                            uuid.uuid4().hex[:16],
                            target_uid,
                            -deducted,
                            new_bal,
                            run_id or entry_id,
                            f"{model} ({action}, {imgs}图 / {t_tok} tokens{rate_tag})",
                            now_iso,
                        ),
                    )
                else:
                    new_bal = cur_bal

                conn.execute(
                    """
                    INSERT INTO usage_logs (
                        id, user_id, timestamp, date, month, run_id, anchor_group,
                        action, model, model_type, prompt_tokens, completion_tokens,
                        total_tokens, images_generated, cost_micro, cost_cny, duration_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_id,
                        target_uid,
                        now_iso,
                        now.strftime("%Y-%m-%d"),
                        now.strftime("%Y-%m"),
                        run_id,
                        anchor_group,
                        action,
                        model,
                        model_type,
                        p_tok,
                        c_tok,
                        t_tok,
                        imgs,
                        cost_micro,
                        round(cost_cny, 6),
                        int(duration_ms or 0),
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    return {
        "id": entry_id,
        "user_id": target_uid,
        "timestamp": now_iso,
        "date": now.strftime("%Y-%m-%d"),
        "month": now.strftime("%Y-%m"),
        "run_id": run_id,
        "anchor_group": anchor_group,
        "action": action,
        "model": model,
        "model_type": model_type,
        "prompt_tokens": p_tok,
        "completion_tokens": c_tok,
        "total_tokens": t_tok,
        "images_generated": imgs,
        "estimated_cost_cny": round(cost_cny, 6),
        "cost_cny": round(cost_cny, 6),
        "balance_after_cny": micro_to_cny(new_bal, 4),
        "duration_ms": int(duration_ms or 0),
    }


def admin_adjust_balance(user_id: int, delta_cny: float, note: str = "") -> Dict[str, Any]:
    delta_micro = cny_to_micro(delta_cny)
    if delta_micro == 0:
        raise ValueError("调账金额不能为 0")
    now = _now_iso()
    desc = note.strip() or ("超级管理员手动充值" if delta_micro > 0 else "超级管理员余额扣减")

    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT balance_micro FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if not row:
                    raise ValueError("用户不存在")
                new_bal = int(row["balance_micro"]) + delta_micro
                if new_bal < 0:
                    raise ValueError("扣减后余额不能为负数")
                if delta_micro > 0:
                    conn.execute(
                        "UPDATE users SET balance_micro = ?, total_recharged_micro = total_recharged_micro + ? WHERE id = ?",
                        (new_bal, delta_micro, int(user_id)),
                    )
                    out_no = f"ADM{datetime.now().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:6].upper()}"
                    conn.execute(
                        """
                        INSERT INTO recharge_orders (
                            out_trade_no, user_id, amount_cny, amount_micro, channel,
                            status, alipay_trade_no, pay_url, created_at, paid_at, note
                        ) VALUES (?, ?, ?, ?, 'admin_adjust', 'paid', 'ADMIN', '', ?, ?, ?)
                        """,
                        (out_no, int(user_id), round(delta_cny, 2), delta_micro, now, now, desc),
                    )
                else:
                    conn.execute(
                        "UPDATE users SET balance_micro = ? WHERE id = ?",
                        (new_bal, int(user_id)),
                    )
                    out_no = "ADMIN_DEDUCT"

                conn.execute(
                    """
                    INSERT INTO balance_transactions (
                        id, user_id, tx_type, amount_micro, balance_after_micro,
                        ref_id, description, created_at
                    ) VALUES (?, ?, 'admin_adjust', ?, ?, ?, ?, ?)
                    """,
                    (uuid.uuid4().hex[:16], int(user_id), delta_micro, new_bal, out_no, desc, now),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    return get_user_by_id(user_id)  # type: ignore[return-value]


# ================= 支付宝充值订单与余额流水 =================

def create_recharge_order(
    user_id: int,
    amount_cny: float,
    channel: str = "alipay_page",
    pay_url: str = "",
    note: str = "",
) -> Dict[str, Any]:
    amt = round(float(amount_cny), 2)
    if amt < 0.01 or amt > 10000.0:
        raise ValueError("单次充值金额需在 ¥0.01 ~ ¥10,000 之间")
    amt_micro = cny_to_micro(amt)
    out_trade_no = f"MS{datetime.now().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:8].upper()}"
    now = _now_iso()

    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO recharge_orders (
                    out_trade_no, user_id, amount_cny, amount_micro, channel,
                    status, alipay_trade_no, pay_url, created_at, paid_at, note
                ) VALUES (?, ?, ?, ?, ?, 'pending', '', ?, ?, '', ?)
                """,
                (out_trade_no, int(user_id), amt, amt_micro, channel, pay_url, now, note),
            )
            conn.execute("COMMIT;")

    return get_recharge_order(out_trade_no)  # type: ignore[return-value]


def update_recharge_pay_url(out_trade_no: str, pay_url: str) -> None:
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "UPDATE recharge_orders SET pay_url = ? WHERE out_trade_no = ?",
                (pay_url, out_trade_no),
            )
            conn.execute("COMMIT;")


def get_recharge_order(out_trade_no: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT o.*, u.username, u.display_name
            FROM recharge_orders o
            JOIN users u ON u.id = o.user_id
            WHERE o.out_trade_no = ?
            """,
            (out_trade_no.strip(),),
        ).fetchone()
    return dict(row) if row else None


def complete_recharge_order(
    out_trade_no: str,
    alipay_trade_no: str = "",
    paid_amount_cny: Optional[float] = None,
) -> Dict[str, Any]:
    """幂等完成充值订单：仅当状态从 pending -> paid 时入账一次，防止重复回调。"""
    now = _now_iso()
    trade_no = alipay_trade_no.strip() or f"MOCK_{uuid.uuid4().hex[:10].upper()}"

    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                order = conn.execute(
                    "SELECT * FROM recharge_orders WHERE out_trade_no = ?",
                    (out_trade_no.strip(),),
                ).fetchone()
                if not order:
                    raise ValueError(f"充值订单不存在: {out_trade_no}")

                if paid_amount_cny is not None:
                    if abs(float(paid_amount_cny) - float(order["amount_cny"])) > 0.011:
                        raise ValueError("回调金额与订单金额不一致")

                if order["status"] == "closed":
                    raise ValueError(f"充值订单 {out_trade_no} 已关闭，请重新创建充值订单")

                if order["status"] == "paid":
                    user_row = conn.execute(
                        "SELECT balance_micro FROM users WHERE id = ?", (int(order["user_id"]),)
                    ).fetchone()
                    conn.execute("COMMIT;")
                    return {
                        "order": get_recharge_order(out_trade_no),
                        "already_paid": True,
                        "balance_cny": micro_to_cny(int(user_row["balance_micro"]) if user_row else 0, 4),
                    }

                cur = conn.execute(
                    """
                    UPDATE recharge_orders
                    SET status = 'paid', alipay_trade_no = ?, paid_at = ?
                    WHERE out_trade_no = ? AND status = 'pending'
                    """,
                    (trade_no, now, out_trade_no.strip()),
                )
                already_paid = cur.rowcount == 0
                uid = int(order["user_id"])
                amt_micro = int(order["amount_micro"])

                if not already_paid:
                    conn.execute(
                        """
                        UPDATE users
                        SET balance_micro = balance_micro + ?, total_recharged_micro = total_recharged_micro + ?
                        WHERE id = ?
                        """,
                        (amt_micro, amt_micro, uid),
                    )
                    bal_row = conn.execute(
                        "SELECT balance_micro FROM users WHERE id = ?", (uid,)
                    ).fetchone()
                    new_bal = int(bal_row["balance_micro"])
                    conn.execute(
                        """
                        INSERT INTO balance_transactions (
                            id, user_id, tx_type, amount_micro, balance_after_micro,
                            ref_id, description, created_at
                        ) VALUES (?, ?, 'recharge', ?, ?, ?, ?, ?)
                        """,
                        (
                            uuid.uuid4().hex[:16],
                            uid,
                            amt_micro,
                            new_bal,
                            out_trade_no.strip(),
                            f"支付宝充值到账 ¥{float(order['amount_cny']):.2f}",
                            now,
                        ),
                    )
                else:
                    bal_row = conn.execute("SELECT balance_micro FROM users WHERE id = ?", (uid,)).fetchone()
                    new_bal = int(bal_row["balance_micro"]) if bal_row else 0

                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    return {
        "order": get_recharge_order(out_trade_no),
        "already_paid": already_paid,
        "balance_cny": micro_to_cny(new_bal, 4),
    }


def cancel_recharge_order(out_trade_no: str) -> Dict[str, Any]:
    """将待支付充值订单关闭，防止继续支付。"""
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                order = conn.execute(
                    "SELECT status FROM recharge_orders WHERE out_trade_no = ?",
                    (out_trade_no.strip(),),
                ).fetchone()
                if not order:
                    raise ValueError(f"充值订单不存在: {out_trade_no}")
                if order["status"] == "paid":
                    raise ValueError("该订单已支付到账，无法关闭")
                if order["status"] == "pending":
                    conn.execute(
                        "UPDATE recharge_orders SET status = 'closed' WHERE out_trade_no = ? AND status = 'pending'",
                        (out_trade_no.strip(),),
                    )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
    return get_recharge_order(out_trade_no)  # type: ignore[return-value]


def list_recharge_orders(user_id: Optional[int] = None, limit: int = 50) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        if user_id is not None:
            rows = conn.execute(
                """
                SELECT o.*, u.username, u.display_name
                FROM recharge_orders o
                JOIN users u ON u.id = o.user_id
                WHERE o.user_id = ?
                ORDER BY o.created_at DESC
                LIMIT ?
                """,
                (int(user_id), int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT o.*, u.username, u.display_name
                FROM recharge_orders o
                JOIN users u ON u.id = o.user_id
                ORDER BY o.created_at DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
    return [dict(r) for r in rows]


def query_balance_transactions(
    user_id: Optional[int] = None,
    tx_type: str = "",
    start_date: str = "",
    end_date: str = "",
    keyword: str = "",
    limit: int = 200,
) -> Dict[str, Any]:
    clauses: List[str] = []
    params: List[Any] = []

    if user_id is not None:
        clauses.append("t.user_id = ?")
        params.append(int(user_id))
    if tx_type and tx_type.strip() in {"recharge", "consume", "admin_adjust"}:
        clauses.append("t.tx_type = ?")
        params.append(tx_type.strip())
    if start_date and start_date.strip():
        clauses.append("substr(t.created_at, 1, 10) >= ?")
        params.append(start_date.strip())
    if end_date and end_date.strip():
        clauses.append("substr(t.created_at, 1, 10) <= ?")
        params.append(end_date.strip())
    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        clauses.append("(t.description LIKE ? OR t.ref_id LIKE ? OR u.username LIKE ?)")
        params.extend([kw, kw, kw])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql_rows = f"""
        SELECT t.*, u.username, u.display_name
        FROM balance_transactions t
        JOIN users u ON u.id = t.user_id
        {where_sql}
        ORDER BY t.created_at DESC, t.rowid DESC
        LIMIT ?
    """
    sql_sum = f"""
        SELECT
            COUNT(*) AS cnt,
            COALESCE(SUM(CASE WHEN t.amount_micro > 0 THEN t.amount_micro ELSE 0 END), 0) AS total_in_micro,
            COALESCE(SUM(CASE WHEN t.amount_micro < 0 THEN -t.amount_micro ELSE 0 END), 0) AS total_out_micro,
            COALESCE(SUM(t.amount_micro), 0) AS net_micro
        FROM balance_transactions t
        JOIN users u ON u.id = t.user_id
        {where_sql}
    """

    with get_conn() as conn:
        rows = conn.execute(sql_rows, tuple(params) + (int(limit),)).fetchall()
        s_row = conn.execute(sql_sum, tuple(params)).fetchone()

    items: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["amount_cny"] = micro_to_cny(int(d.get("amount_micro", 0)), 4)
        d["balance_after_cny"] = micro_to_cny(int(d.get("balance_after_micro", 0)), 4)
        items.append(d)

    summary = {
        "count": int(s_row["cnt"] or 0),
        "total_in_cny": micro_to_cny(int(s_row["total_in_micro"] or 0), 4),
        "total_out_cny": micro_to_cny(int(s_row["total_out_micro"] or 0), 4),
        "net_cny": micro_to_cny(int(s_row["net_micro"] or 0), 4),
    }
    return {"transactions": items, "summary": summary}


def list_balance_transactions(user_id: Optional[int] = None, limit: int = 80) -> List[Dict[str, Any]]:
    return query_balance_transactions(user_id=user_id, limit=limit)["transactions"]


# ================= 作品归属记录 =================

def register_user_run(run_id: str, user_id: int) -> None:
    if not run_id:
        return
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT OR REPLACE INTO user_runs (run_id, user_id, created_at)
                VALUES (?, ?, ?)
                """,
                (run_id, int(user_id), _now_iso()),
            )
            conn.execute("COMMIT;")


def get_run_owners() -> Dict[str, Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT r.run_id, r.user_id, u.username, u.display_name
            FROM user_runs r
            JOIN users u ON u.id = r.user_id
            """
        ).fetchall()
    return {str(r["run_id"]): dict(r) for r in rows}


def get_admin_overview() -> Dict[str, Any]:
    with get_conn() as conn:
        u_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_users,
                SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_users,
                COALESCE(SUM(balance_micro), 0) AS total_balance_micro,
                COALESCE(SUM(total_recharged_micro), 0) AS total_recharged_micro,
                COALESCE(SUM(total_spent_micro), 0) AS total_spent_micro
            FROM users
            """
        ).fetchone()
        l_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_calls,
                COALESCE(SUM(images_generated), 0) AS total_images,
                COALESCE(SUM(total_tokens), 0) AS total_tokens,
                COALESCE(SUM(cost_micro), 0) AS total_usage_cost_micro
            FROM usage_logs
            """
        ).fetchone()
    return {
        "total_users": int(u_row["total_users"] or 0),
        "active_users": int(u_row["active_users"] or 0),
        "total_balance_cny": micro_to_cny(int(u_row["total_balance_micro"] or 0), 4),
        "total_recharged_cny": micro_to_cny(int(u_row["total_recharged_micro"] or 0), 4),
        "total_spent_cny": micro_to_cny(int(u_row["total_spent_micro"] or 0), 4),
        "total_calls": int(l_row["total_calls"] or 0),
        "total_images": int(l_row["total_images"] or 0),
        "total_tokens": int(l_row["total_tokens"] or 0),
        "total_usage_cost_cny": micro_to_cny(int(l_row["total_usage_cost_micro"] or 0), 4),
    }
