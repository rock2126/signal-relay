"""Telegram / Lark webhook 提取与验签测试"""

import hashlib
import json
import os
import time
from base64 import b64encode

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import lark_webhook
import tg_webhook


# ── Telegram ────────────────────────────────────────────────────────

def _tg_update(text="现在多 4500", chat_id=-100123, user_id=777, key="message"):
    return {
        "update_id": 1,
        key: {
            "message_id": 42,
            "date": int(time.time()),
            "chat": {"id": chat_id, "title": "信号群"},
            "from": {"id": user_id, "first_name": "张", "last_name": "三"},
            "text": text,
        },
    }


def test_tg_extract_basic():
    msg = tg_webhook.extract_message(_tg_update(), chat_ids={-100123})
    assert msg is not None
    assert msg["content"] == "现在多 4500"
    assert msg["sender_name"] == "张 三"
    assert msg["source_type"] == "telegram"
    assert msg["source_name"] == "信号群"
    assert not msg["is_edit"]


def test_tg_chat_filter():
    assert tg_webhook.extract_message(_tg_update(chat_id=-999), chat_ids={-100123}) is None
    # 空集合 = 不过滤
    assert tg_webhook.extract_message(_tg_update(chat_id=-999), chat_ids=set()) is not None


def test_tg_user_filter():
    assert tg_webhook.extract_message(_tg_update(user_id=888), user_ids={777}) is None
    assert tg_webhook.extract_message(_tg_update(user_id=777), user_ids={777}) is not None


def test_tg_channel_post_and_edit():
    assert tg_webhook.extract_message(_tg_update(key="channel_post")) is not None
    edited = tg_webhook.extract_message(_tg_update(key="edited_message"))
    assert edited is not None and edited["is_edit"]


def test_tg_non_text_ignored():
    update = {"update_id": 1, "message": {"message_id": 1, "chat": {"id": 1}, "photo": []}}
    assert tg_webhook.extract_message(update) is None


def test_parse_id_set():
    assert tg_webhook.parse_id_set("-100123, 777,,abc") == {-100123, 777}
    assert tg_webhook.parse_id_set("") == set()


# ── Lark 验签 ───────────────────────────────────────────────────────

def _lark_sign(ts, nonce, key, body):
    return hashlib.sha256((ts + nonce + key + body).encode()).hexdigest()


def test_lark_signature_roundtrip():
    ts = str(int(time.time()))
    body = '{"event": {}}'
    sig = _lark_sign(ts, "n0nce", "ekey", body)
    assert lark_webhook.verify_signature(ts, "n0nce", sig, body, encrypt_key="ekey")
    assert not lark_webhook.verify_signature(ts, "n0nce", "bad", body, encrypt_key="ekey")
    # encrypt_key 优先于 verification_token
    assert not lark_webhook.verify_signature(
        ts, "n0nce", _lark_sign(ts, "n0nce", "vtoken", body), body,
        encrypt_key="ekey", verification_token="vtoken",
    )


def test_lark_signature_expired_timestamp():
    ts = str(int(time.time()) - 600)
    sig = _lark_sign(ts, "n", "k", "{}")
    assert not lark_webhook.verify_signature(ts, "n", sig, "{}", encrypt_key="k")


# ── Lark 解密（飞书官方 AES-256-CBC：key=SHA256(EncryptKey), iv[16]+ct, PKCS7） ──

def lark_encrypt(key_str: str, payload: dict) -> str:
    """按飞书官方方案加密（测试/探针共用）。"""
    key = hashlib.sha256(key_str.encode()).digest()
    iv = os.urandom(16)
    data = json.dumps(payload).encode()
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return b64encode(iv + enc.update(data) + enc.finalize()).decode()


async def test_lark_decrypt_roundtrip():
    payload = {"encrypt": lark_encrypt("my-encrypt-key", {"header": {"event_type": "im.message.receive_v1"}, "event": {}})}
    out = await lark_webhook.decrypt_event(payload, "my-encrypt-key")
    assert out is not None
    assert out["header"]["event_type"] == "im.message.receive_v1"


async def test_lark_decrypt_wrong_key_returns_none():
    payload = {"encrypt": lark_encrypt("key-a", {"type": "url_verification"})}
    assert await lark_webhook.decrypt_event(payload, "key-b") is None


async def test_lark_decrypt_failure_returns_none():
    assert await lark_webhook.decrypt_event({"encrypt": "not-base64!!"}, "any-key") is None


async def test_lark_no_key_passthrough():
    data = {"event": {"x": 1}}
    assert await lark_webhook.decrypt_event(data, "") is data


# ── Lark 事件提取 ───────────────────────────────────────────────────

def _lark_event(text="止损调到 4480", chat_id="oc_abc", sender="ou_1", msg_type="text"):
    return {
        "header": {"event_type": "im.message.receive_v1", "event_id": "evt_1"},
        "event": {
            "message": {
                "message_id": "om_1",
                "chat_id": chat_id,
                "message_type": msg_type,
                "content": json.dumps({"text": text}),
                "create_time": str(int(time.time() * 1000)),
            },
            "sender": {"sender_id": {"open_id": sender}},
        },
    }


def test_lark_extract_basic():
    msg = lark_webhook.extract_message(_lark_event(), chat_ids={"oc_abc"})
    assert msg is not None
    assert msg["content"] == "止损调到 4480"
    assert msg["event_id"] == "evt_1"
    assert msg["source_type"] == "lark"


def test_lark_extract_filters():
    assert lark_webhook.extract_message(_lark_event(chat_id="oc_other"), chat_ids={"oc_abc"}) is None
    assert lark_webhook.extract_message(_lark_event(sender="ou_2"), user_ids={"ou_1"}) is None
    assert lark_webhook.extract_message(_lark_event(msg_type="image")) is None
    assert lark_webhook.extract_message({"header": {"event_type": "other"}}) is None


def test_lark_extract_post_rich_text():
    """post 富文本消息（真实飞书客户端带格式喊单）"""
    event = _lark_event()
    event["event"]["message"]["message_type"] = "post"
    event["event"]["message"]["content"] = json.dumps({
        "title": "",
        "content": [[{"tag": "text", "text": "现在多 4400", "style": []}],
                    [{"tag": "text", "text": "止损4380", "style": []}]],
    })
    msg = lark_webhook.extract_message(event)
    assert msg is not None
    assert msg["content"] == "现在多 4400\n止损4380"

    # 非文本类型（图片）仍忽略
    event["event"]["message"]["message_type"] = "image"
    assert lark_webhook.extract_message(event) is None
