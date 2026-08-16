"""Lark/飞书 Webhook 处理 — 验签、解密、事件提取。

从 relay `src/collector/lark.py` 移植（去掉 lark-oapi SDK 依赖，
Webhook 事件订阅模式不需要 SDK）。算法与 relay 保持一字不差：
- 签名: sha256(timestamp + nonce + key + body)，key 优先 encrypt_key
- 解密: AES-256-GCM，Base64(nonce[12] + ciphertext + tag)
"""

import hashlib
import json
import time
from base64 import b64decode
from typing import Optional

# cryptography 惰性导入：PyPI 版 wheel 在 Pyodide 下启动即崩（WASM abort），
# 只有飞书"加密模式"才需要 AESGCM；验签走 stdlib hashlib，不受影响。
# 若需加密模式，改用 Pyodide 内置 cryptography 版本或 WebCrypto FFI。


def verify_signature(
    timestamp: str,
    nonce: str,
    signature: str,
    body: str,
    *,
    encrypt_key: str = "",
    verification_token: str = "",
    now: Optional[int] = None,
) -> bool:
    """验证飞书请求签名（含 5 分钟防重放窗口）。"""
    if not timestamp or not nonce or not signature:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    current_ts = now if now is not None else int(time.time())
    if abs(current_ts - ts) > 300:
        return False

    key = encrypt_key if encrypt_key else verification_token
    if not key:
        return False
    sign_base = timestamp + nonce + key + body
    expected = hashlib.sha256(sign_base.encode()).hexdigest()
    return signature == expected


def decrypt_event(event_data: dict, encrypt_key: str) -> Optional[dict]:
    """解密加密事件；未加密原样返回；解密失败返回 None（事件丢弃）。"""
    if not encrypt_key:
        return event_data
    encrypt_data = event_data.get("encrypt")
    if not encrypt_data:
        return event_data
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key = b64decode(encrypt_key)
        encrypted = b64decode(encrypt_data)
        nonce = encrypted[:12]
        ciphertext_with_tag = encrypted[12:]
        aesgcm = AESGCM(key)
        decrypted = aesgcm.decrypt(nonce, ciphertext_with_tag, None)
        return json.loads(decrypted.decode())
    except Exception:
        return None


def extract_message(
    event_data: dict,
    *,
    chat_ids: Optional[set[str]] = None,
    user_ids: Optional[set[str]] = None,
    source_name: str = "Lark",
) -> Optional[dict]:
    """从 im.message.receive_v1 事件提取文本消息（过滤逻辑与 relay 一致）。

    Returns:
        {message_id, event_id, chat_id, sender_id, sender_name, content,
         source_type, source_name, collector_name, ts} 或 None（非目标消息）
    """
    event_type = event_data.get("event_type", "")
    if not event_type:
        event_type = (event_data.get("header") or {}).get("event_type", "")
    if event_type != "im.message.receive_v1":
        return None

    event = event_data.get("event") or {}
    message = event.get("message") or {}
    sender = event.get("sender") or {}

    chat_id = message.get("chat_id", "")
    if chat_ids and chat_id not in chat_ids:
        return None

    sender_id = (sender.get("sender_id") or {}).get("open_id", "")
    if user_ids and sender_id not in user_ids:
        return None

    if message.get("message_type", "") != "text":
        return None

    content_json = message.get("content", "{}")
    try:
        content_data = json.loads(content_json) if isinstance(content_json, str) else content_json
        content = content_data.get("text", "")
    except json.JSONDecodeError:
        content = str(content_json)
    if not content.strip():
        return None

    event_id = (event_data.get("header") or {}).get("event_id", "") or event_data.get("event_id", "")
    try:
        ts = int(message.get("create_time", 0)) // 1000
    except (TypeError, ValueError):
        ts = 0

    return {
        "message_id": message.get("message_id", ""),
        "event_id": event_id,
        "chat_id": chat_id,
        "sender_id": sender_id,
        "sender_name": sender_id,
        "content": content,
        "source_type": "lark",
        "source_name": source_name,
        "collector_name": source_name,
        "ts": ts or int(time.time()),
    }
