"""Telegram Webhook 处理 — update 提取与过滤。

对应 relay `src/collector/telegram.py` 的消息过滤语义：
chat_id 白名单、user_id 白名单（可选）、仅文本（text/caption）。
Long Polling 在 Workers 上不存在，setWebhook 后 Telegram 主动推送。
"""

import time
from typing import Optional


def extract_message(
    update: dict,
    *,
    chat_ids: Optional[set[int]] = None,
    user_ids: Optional[set[int]] = None,
    source_name: str = "Telegram",
) -> Optional[dict]:
    """从 Telegram update 提取文本消息。

    支持 message / channel_post / edited_message（is_edit 标记）。
    Returns 与 lark_webhook.extract_message 相同的 dict 结构，或 None。
    """
    is_edit = False
    msg = update.get("message") or update.get("channel_post")
    if msg is None:
        msg = update.get("edited_message") or update.get("edited_channel_post")
        if msg is None:
            return None
        is_edit = True

    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if chat_ids and chat_id not in chat_ids:
        return None

    sender = msg.get("from") or {}
    sender_id = sender.get("id")
    if user_ids and sender_id is not None and sender_id not in user_ids:
        return None

    content = msg.get("text") or msg.get("caption") or ""
    if not content.strip():
        return None

    first = sender.get("first_name", "")
    last = sender.get("last_name", "")
    sender_name = (f"{first} {last}".strip()
                   or sender.get("username", "")
                   or chat.get("title", "")
                   or str(sender_id or ""))

    return {
        "message_id": str(msg.get("message_id", "")),
        "event_id": f"tg_{chat_id}_{msg.get('message_id', '')}{'_edit' if is_edit else ''}",
        "chat_id": str(chat_id),
        "sender_id": str(sender_id or ""),
        "sender_name": sender_name,
        "content": content,
        "source_type": "telegram",
        "source_name": chat.get("title", "") or source_name,
        "collector_name": source_name,
        "ts": int(msg.get("edit_date") or msg.get("date") or time.time()),
        "is_edit": is_edit,
        "reply_to_message_id": str((msg.get("reply_to_message") or {}).get("message_id", "")),
    }


def parse_id_set(raw: str) -> set[int]:
    """解析逗号分隔的 ID 列表（环境变量），空串 → 空集合（不过滤）。"""
    result = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            result.add(int(part))
        except ValueError:
            continue
    return result
