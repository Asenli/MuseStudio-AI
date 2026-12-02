"""
支付宝当面付 / 电脑网站支付（alipay.trade.page.pay）与本地测试收银台服务。

支持三种模式（通过 .env 或超管后台配置）：
- mock_test：未配置真实支付宝密钥时的本地测试收银台（默认允许），方便完整联调充值->余额到账->扣费拦截；
- sandbox：支付宝开放平台沙箱环境（openapi-sandbox.dl.alipaydev.com）；
- official：支付宝正式生产环境（openapi.alipay.com），使用 RSA2 (SHA256WithRSA) 签名与验签。
"""

import base64
import json
import os
from datetime import datetime
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

OFFICIAL_GATEWAY = "https://openapi.alipay.com/gateway.do"
SANDBOX_GATEWAY = "https://openapi-sandbox.dl.alipaydev.com/gateway.do"


def _normalize_pem(raw_key: str, kind: str) -> str:
    """将单行 Base64 或标准 PEM 字符串规范化为标准 64 列折行 PEM 格式。"""
    s = (raw_key or "").strip().replace("\\n", "\n")
    if not s:
        return ""
    if "-----BEGIN " in s:
        return s

    compact = "".join(s.split())
    lines = [compact[i : i + 64] for i in range(0, len(compact), 64)]
    body = "\n".join(lines)
    if kind == "public":
        return f"-----BEGIN PUBLIC KEY-----\n{body}\n-----END PUBLIC KEY-----"
    return f"-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----"


def _load_private_key(raw_key: str):
    pem = _normalize_pem(raw_key, "private")
    if not pem:
        raise ValueError("未配置 ALIPAY_PRIVATE_KEY")
    try:
        return serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    except Exception:
        # 兼容未带头的 PKCS#1 RSA 私钥
        compact = "".join(raw_key.strip().split())
        if "-----BEGIN " not in raw_key:
            lines = [compact[i : i + 64] for i in range(0, len(compact), 64)]
            rsa_pem = "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END RSA PRIVATE KEY-----"
            return serialization.load_pem_private_key(rsa_pem.encode("utf-8"), password=None)
        raise


def _load_public_key(raw_key: str):
    pem = _normalize_pem(raw_key, "public")
    if not pem:
        raise ValueError("未配置 ALIPAY_PUBLIC_KEY")
    return serialization.load_pem_public_key(pem.encode("utf-8"))


def _get_settings() -> Dict[str, Any]:
    mode = os.getenv("ALIPAY_MODE", "").strip().lower()
    app_id = os.getenv("ALIPAY_APP_ID", "").strip()
    priv = os.getenv("ALIPAY_PRIVATE_KEY", "").strip()
    pub = os.getenv("ALIPAY_PUBLIC_KEY", "").strip()
    allow_mock = os.getenv("ALIPAY_ALLOW_MOCK", "true").strip().lower() != "false"

    configured = bool(app_id and priv and pub)
    if mode not in {"mock_test", "sandbox", "official"}:
        mode = "mock_test" if not configured else "official"

    gateway = os.getenv("ALIPAY_GATEWAY", "").strip()
    if not gateway:
        gateway = SANDBOX_GATEWAY if mode == "sandbox" else OFFICIAL_GATEWAY

    notify_url = os.getenv("ALIPAY_NOTIFY_URL", "http://127.0.0.1:8765/api/alipay/notify").strip()
    return_url = os.getenv("ALIPAY_RETURN_URL", "http://127.0.0.1:8765/#wallet").strip()

    return {
        "mode": mode,
        "configured": configured,
        "app_id": app_id,
        "private_key": priv,
        "public_key": pub,
        "gateway": gateway,
        "notify_url": notify_url,
        "return_url": return_url,
        "allow_mock": allow_mock,
    }


def is_mock_mode() -> bool:
    cfg = _get_settings()
    if cfg["mode"] == "mock_test":
        return True
    if not cfg["configured"] and cfg["allow_mock"]:
        return True
    return False


def get_alipay_public_status() -> Dict[str, Any]:
    cfg = _get_settings()
    mock_active = is_mock_mode()
    return {
        "mode": "mock_test" if mock_active else cfg["mode"],
        "configured": cfg["configured"],
        "is_mock": mock_active,
        "app_id": cfg["app_id"],
        "gateway": cfg["gateway"],
        "notify_url": cfg["notify_url"],
        "return_url": cfg["return_url"],
        "allow_mock": cfg["allow_mock"],
        "private_key_set": bool(cfg["private_key"]),
        "public_key_set": bool(cfg["public_key"]),
    }


def _build_unsigned_string(params: Dict[str, Any], exclude_keys: Optional[set] = None) -> str:
    skip = exclude_keys or set()
    items = []
    for k in sorted(params.keys()):
        if k in skip:
            continue
        v = params[k]
        if v is None or v == "":
            continue
        items.append(f"{k}={v}")
    return "&".join(items)


def sign_rsa2(unsigned_str: str, private_key_str: str) -> str:
    priv = _load_private_key(private_key_str)
    sig = priv.sign(unsigned_str.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(sig).decode("utf-8")


def verify_rsa2(unsigned_str: str, sign_b64: str, public_key_str: str) -> bool:
    try:
        pub = _load_public_key(public_key_str)
        sig = base64.b64decode(sign_b64)
        pub.verify(sig, unsigned_str.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
        return True
    except (InvalidSignature, Exception):
        return False


def build_page_pay_url(
    out_trade_no: str,
    amount_cny: float,
    subject: str = "MuseStudio 账户余额充值",
    override_cfg: Optional[Dict[str, str]] = None,
) -> str:
    """生成支付宝电脑网站支付（alipay.trade.page.pay）带 RSA2 签名的跳转 URL。"""
    cfg = _get_settings()
    if override_cfg:
        cfg.update(override_cfg)
    if not (cfg["app_id"] and cfg["private_key"]):
        raise ValueError("尚未配置支付宝 AppID 与应用私钥，无法发起真实支付宝收款。")

    biz_content = json.dumps(
        {
            "out_trade_no": out_trade_no,
            "product_code": "FAST_INSTANT_TRADE_PAY",
            "total_amount": f"{float(amount_cny):.2f}",
            "subject": subject,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )

    params: Dict[str, str] = {
        "app_id": cfg["app_id"],
        "method": "alipay.trade.page.pay",
        "format": "JSON",
        "return_url": cfg["return_url"],
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.0",
        "notify_url": cfg["notify_url"],
        "biz_content": biz_content,
    }
    unsigned = _build_unsigned_string(params)
    params["sign"] = sign_rsa2(unsigned, cfg["private_key"])
    return f"{cfg['gateway']}?{urlencode(params)}"


def verify_notify_signature(params: Dict[str, str], public_key_override: Optional[str] = None) -> bool:
    """验证支付宝异步回调参数中的 RSA2 签名。"""
    cfg = _get_settings()
    pub_key = (public_key_override if public_key_override is not None else cfg["public_key"]).strip()
    sign = (params.get("sign") or "").strip()
    if not pub_key or not sign:
        return False
    unsigned = _build_unsigned_string(params, exclude_keys={"sign", "sign_type"})
    return verify_rsa2(unsigned, sign, pub_key)


def query_trade_status(out_trade_no: str) -> Dict[str, Any]:
    """主动调用 alipay.trade.query 查询订单支付状态。"""
    cfg = _get_settings()
    if not (cfg["app_id"] and cfg["private_key"]):
        return {"paid": False, "trade_status": "NOT_CONFIGURED", "trade_no": "", "total_amount": ""}

    biz_content = json.dumps({"out_trade_no": out_trade_no}, separators=(",", ":"))
    params: Dict[str, str] = {
        "app_id": cfg["app_id"],
        "method": "alipay.trade.query",
        "format": "JSON",
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.0",
        "biz_content": biz_content,
    }
    params["sign"] = sign_rsa2(_build_unsigned_string(params), cfg["private_key"])

    resp = requests.post(cfg["gateway"], data=params, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    res = data.get("alipay_trade_query_response") or {}
    trade_status = str(res.get("trade_status", ""))
    paid = trade_status in {"TRADE_SUCCESS", "TRADE_FINISHED"}
    return {
        "paid": paid,
        "trade_status": trade_status,
        "trade_no": str(res.get("trade_no", "")),
        "total_amount": str(res.get("total_amount", "")),
        "code": str(res.get("code", "")),
        "msg": str(res.get("sub_msg") or res.get("msg") or ""),
    }
