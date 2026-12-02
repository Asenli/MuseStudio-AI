"""
火山方舟（Volcengine Ark）模型用量与计费记录与统计模块（SQLite 持久化）。

所有调用明细、用户归属、模型定价与实时扣费统一存储在 `data/muse_studio.db`（已被 .gitignore 忽略）。
支持按：用户隔离 / 超级管理员全局或按用户筛选 / 总用量 / 今日 / 按天 / 按月 / 按模型 / 按每次任务 维度实时聚合统计。
"""

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from src.database import (
    DB_LOCK,
    DB_PATH,
    MICRO_PER_CNY,
    calculate_cost_micro,
    get_conn,
    init_db,
    micro_to_cny,
    record_usage_and_deduct,
)

# 常用火山方舟模型目录与默认参考单价
DEFAULT_IMAGE_MODELS: List[Dict[str, str]] = [
    {"id": "doubao-seedream-4-0-20260415", "label": "Doubao-Seedream-4.0 (200张免费额度)", "price_note": "约 ¥0.20/张"},
    {"id": "doubao-seedream-5-5-261028", "label": "Doubao-Seedream-5.5 (旗舰画质)", "price_note": "约 ¥0.28/张"},
    {"id": "doubao-seedream-5-0-flash-260915", "label": "Doubao-Seedream-5.0-flash", "price_note": "约 ¥0.20/张"},
    {"id": "doubao-seedream-5-0-pro-260628", "label": "Doubao-Seedream-5.0-pro", "price_note": "约 ¥0.25/张"},
]

DEFAULT_LLM_MODELS: List[Dict[str, str]] = [
    {"id": "doubao-seed-2-1-lite-260915", "label": "Doubao-Seed-2.1-lite (50万免费Tokens)", "price_note": "约 ¥0.0008/千Tokens"},
    {"id": "doubao-seed-2-1-pro-260915", "label": "Doubao-Seed-2.1-pro (50万免费Tokens)", "price_note": "约 ¥0.006/千Tokens"},
    {"id": "doubao-seed-2-0-lite-260428", "label": "Doubao-Seed-2.0-lite", "price_note": "约 ¥0.0006/千Tokens"},
    {"id": "doubao-seed-2-0-mini-260428", "label": "Doubao-Seed-2.0-mini", "price_note": "约 ¥0.0002/千Tokens"},
]

MODEL_PRICING_CNY: Dict[str, Dict[str, float]] = {
    "doubao-seedream-4-0-20260415": {"per_image": 0.20},
    "doubao-seedream-5-5-261028": {"per_image": 0.28},
    "doubao-seedream-5-0-flash-260915": {"per_image": 0.20},
    "doubao-seedream-5-0-pro-260628": {"per_image": 0.25},
    "doubao-seed-2-1-lite-260915": {"per_1k_in": 0.0008, "per_1k_out": 0.0024},
    "doubao-seed-2-1-pro-260915": {"per_1k_in": 0.0060, "per_1k_out": 0.0180},
    "doubao-seed-2-0-lite-260428": {"per_1k_in": 0.0006, "per_1k_out": 0.0018},
    "doubao-seed-2-0-mini-260428": {"per_1k_in": 0.0002, "per_1k_out": 0.0008},
}


def _ensure_ready() -> None:
    if not DB_PATH.exists():
        init_db()


def estimate_cost_cny(
    model: str,
    model_type: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    images_generated: int = 0,
) -> float:
    """读取超级管理员设置的实时模型计费规则计算费用（元）。"""
    _ensure_ready()
    micro = calculate_cost_micro(
        model_id=model,
        model_type=model_type,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        images_generated=images_generated,
    )
    return round(micro / MICRO_PER_CNY, 6)


def record_usage(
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
    """写入 SQLite 用量账本并从对应用户余额扣费。"""
    _ensure_ready()
    return record_usage_and_deduct(
        action=action,
        model=model,
        model_type=model_type,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        images_generated=images_generated,
        duration_ms=duration_ms,
        run_id=run_id,
        anchor_group=anchor_group,
        user_id=user_id,
        enforce_deduct=enforce_deduct,
    )


def clear_usage_logs(user_id: Optional[int] = None) -> None:
    _ensure_ready()
    with DB_LOCK:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            if user_id is not None:
                conn.execute("DELETE FROM usage_logs WHERE user_id = ?", (int(user_id),))
            else:
                conn.execute("DELETE FROM usage_logs")
            conn.execute("COMMIT;")


def _read_records_from_db(user_id: Optional[int] = None) -> List[Dict[str, Any]]:
    _ensure_ready()
    with get_conn() as conn:
        if user_id is not None:
            rows = conn.execute(
                """
                SELECT l.*, u.username, u.display_name
                FROM usage_logs l
                LEFT JOIN users u ON u.id = l.user_id
                WHERE l.user_id = ?
                ORDER BY l.timestamp ASC, l.rowid ASC
                """,
                (int(user_id),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT l.*, u.username, u.display_name
                FROM usage_logs l
                LEFT JOIN users u ON u.id = l.user_id
                ORDER BY l.timestamp ASC, l.rowid ASC
                """
            ).fetchall()

    records: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        cost_val = micro_to_cny(int(d.get("cost_micro", 0)), 6)
        d["cost_cny"] = cost_val
        d["estimated_cost_cny"] = cost_val
        records.append(d)
    return records


def _sum_records(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    total_micro = sum(int(x.get("cost_micro", 0)) for x in items)
    total_cny = micro_to_cny(total_micro, 4)
    return {
        "calls": len(items),
        "images_generated": sum(int(x.get("images_generated", 0)) for x in items),
        "prompt_tokens": sum(int(x.get("prompt_tokens", 0)) for x in items),
        "completion_tokens": sum(int(x.get("completion_tokens", 0)) for x in items),
        "total_tokens": sum(int(x.get("total_tokens", 0)) for x in items),
        "estimated_cost_cny": total_cny,
        "cost_cny": total_cny,
    }


def get_usage_summary(
    range_type: str = "all",
    model_filter: str = "",
    date_str: str = "",
    month_str: str = "",
    user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """聚合返回总用量、今日/本月统计、按天趋势、按月趋势、按模型拆分与每次任务消耗。"""
    all_records = _read_records_from_db(user_id=user_id)
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    curr_month_str = now.strftime("%Y-%m")

    today_records = [r for r in all_records if r.get("date") == today_str]
    month_records = [r for r in all_records if r.get("month") == curr_month_str]

    filtered = list(all_records)
    if model_filter:
        filtered = [r for r in filtered if r.get("model") == model_filter]

    if range_type == "today":
        filtered = [r for r in filtered if r.get("date") == today_str]
    elif range_type == "day":
        target_d = date_str.strip() or today_str
        filtered = [r for r in filtered if r.get("date") == target_d]
    elif range_type == "month":
        target_m = month_str.strip() or curr_month_str
        filtered = [r for r in filtered if r.get("month") == target_m]

    # 按模型统计
    model_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in filtered:
        model_buckets[r.get("model", "unknown")].append(r)

    by_model = []
    for m_name, items in model_buckets.items():
        agg = _sum_records(items)
        agg["model"] = m_name
        agg["model_type"] = items[-1].get("model_type", "llm")
        by_model.append(agg)
    by_model.sort(key=lambda x: (x["images_generated"], x["total_tokens"], x["calls"]), reverse=True)

    # 按天趋势
    day_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    trend_source = all_records if not model_filter else [r for r in all_records if r.get("model") == model_filter]
    for r in trend_source:
        day_buckets[r.get("date", "")].append(r)

    daily_trend = []
    if range_type == "month":
        target_m = month_str.strip() or curr_month_str
        days_in_m = sorted([d for d in day_buckets.keys() if d.startswith(target_m)])
        for d in days_in_m:
            row = _sum_records(day_buckets[d])
            row["label"] = d[5:]
            row["date"] = d
            daily_trend.append(row)
    else:
        for offset in range(13, -1, -1):
            d = (now - timedelta(days=offset)).strftime("%Y-%m-%d")
            row = _sum_records(day_buckets.get(d, []))
            row["label"] = d[5:]
            row["date"] = d
            daily_trend.append(row)

    # 按月趋势（近12个月）
    month_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in trend_source:
        month_buckets[r.get("month", "")].append(r)

    monthly_trend = []
    year, month = now.year, now.month
    months_seq = []
    for _ in range(12):
        months_seq.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    for m_key in reversed(months_seq):
        row = _sum_records(month_buckets.get(m_key, []))
        row["label"] = m_key
        row["month"] = m_key
        monthly_trend.append(row)

    # 按每次任务汇总（run_id）
    run_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in filtered:
        rid = r.get("run_id") or r.get("timestamp", "")
        run_buckets[rid].append(r)

    by_run = []
    for rid, items in run_buckets.items():
        agg = _sum_records(items)
        agg["run_id"] = rid
        agg["timestamp"] = items[-1].get("timestamp", "")
        agg["anchor_group"] = items[-1].get("anchor_group", "")
        agg["username"] = items[-1].get("username") or ""
        agg["models"] = sorted({it.get("model", "") for it in items if it.get("model")})
        by_run.append(agg)
    by_run.sort(key=lambda x: x["timestamp"], reverse=True)

    available_models = sorted({r.get("model", "") for r in all_records if r.get("model")})

    return {
        "range_type": range_type,
        "user_id": user_id,
        "today": today_str,
        "current_month": curr_month_str,
        "totals": _sum_records(filtered),
        "today_totals": _sum_records(today_records),
        "month_totals": _sum_records(month_records),
        "all_totals": _sum_records(all_records),
        "available_models": available_models,
        "by_model": by_model,
        "daily_trend": daily_trend,
        "monthly_trend": monthly_trend,
        "by_run": by_run[:50],
        "recent_calls": list(reversed(filtered[-60:])),
    }
