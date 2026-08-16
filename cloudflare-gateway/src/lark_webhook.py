"""Lark/飞书 Webhook 处理 — 验签、解密、事件提取。

从 relay `src/collector/lark.py` 移植（去掉 lark-oapi SDK 依赖，
Webhook 事件订阅模式不需要 SDK）。算法与 relay 保持一字不差：
- 签名: sha256(timestamp + nonce + key + body)，key 优先 encrypt_key
- 解密: AES-256-GCM，Base64(nonce[12] + ciphertext + tag)
"""

import hashlib
import json
import sys
import time
from base64 import b64decode
from typing import Optional

# 飞书官方加密方案：AES-256-CBC，密钥 = SHA256(Encrypt Key 字符串)，
# 密文 = Base64(iv[16] + ciphertext)，PKCS7 填充。
# 解密双实现：
# - Workers (Pyodide): WebCrypto FFI —— PyPI 的 cryptography wheel 在
#   Pyodide 下 import 即 WASM abort，绝不能在该环境导入
# - 本地/VM: cryptography（惰性导入，仅解密路径需要）
_IS_WORKERS = sys.platform == "emscripten"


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


async def _webcrypto_aes_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    """Workers 环境下用 WebCrypto 做 AES-256-CBC 解密（自动去 PKCS7 填充）。"""
    import js
    from pyodide.ffi import to_js

    algo = js.Object.new()
    algo.name = "AES-CBC"
    crypto_key = await js.crypto.subtle.importKey(
        "raw", to_js(key), algo, False, to_js(["decrypt"]),
    )
    params = js.Object.new()
    params.name = "AES-CBC"
    params.iv = to_js(iv)
    buf = await js.crypto.subtle.decrypt(params, crypto_key, to_js(ciphertext))
    return bytes(js.Uint8Array.new(buf).to_py())


async def decrypt_event(event_data: dict, encrypt_key: str) -> Optional[dict]:
    """解密加密事件（飞书官方 AES-256-CBC 方案）；未加密原样返回；失败返回 None。"""
    if not encrypt_key:
        return event_data
    encrypt_data = event_data.get("encrypt")
    if not encrypt_data:
        return event_data
    try:
        key = hashlib.sha256(encrypt_key.encode()).digest()
        encrypted = b64decode(encrypt_data)
        iv = encrypted[:16]
        ciphertext = encrypted[16:]
        if _IS_WORKERS:
            decrypted = await _webcrypto_aes_cbc_decrypt(key, iv, ciphertext)
        else:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

            decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            padded = decryptor.update(ciphertext) + decryptor.finalize()
            decrypted = padded[: -padded[-1]]  # PKCS7 去填充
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

    msg_type = message.get("message_type", "")
    if msg_type not in ("text", "post"):
        return None

    content_json = message.get("content", "{}")
    try:
        content_data = json.loads(content_json) if isinstance(content_json, str) else content_json
    except json.JSONDecodeError:
        content_data = {"text": str(content_json)}

    if msg_type == "text":
        content = content_data.get("text", "")
    else:
        # post 富文本：标题 + 逐行拼接所有 text 段（飞书客户端带格式的喊单常为此类型）
        parts = []
        title = content_data.get("title", "")
        if title:
            parts.append(title)
        for line in content_data.get("content") or []:
            segs = [seg.get("text", "") for seg in line if seg.get("tag") == "text"]
            if segs:
                parts.append("".join(segs))
        content = "\n".join(parts)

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
