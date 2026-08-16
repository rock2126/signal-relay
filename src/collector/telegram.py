"""Telegram消息收集器"""

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from queue import Queue, Empty
from typing import Optional

import requests
from loguru import logger

from .base import BaseCollector, Message, MessageSourceType, CollectorRegistry

# 持久化 offset 的路径（~/.relay/）
# 按 chat_id 分文件，避免同一机器跑多个不同群的实例互相覆盖
_OFFSET_DIR = Path.home() / ".relay"


def _ensure_offset_dir() -> None:
    try:
        _OFFSET_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


_ensure_offset_dir()


def _offset_file(chat_id: int) -> Path:
    return _OFFSET_DIR / f"tg_offset_{chat_id}.json"


def _save_offset(chat_id: int, offset: int) -> None:
    try:
        with open(_offset_file(chat_id), "w") as f:
            json.dump({"chat_id": chat_id, "offset": offset}, f)
    except Exception as e:
        logger.debug(f"Failed to save TG offset: {e}")


def _load_offset(chat_id: int) -> int:
    try:
        fp = _offset_file(chat_id)
        if fp.exists():
            with open(fp) as f:
                data = json.load(f)
            if data.get("chat_id") == chat_id:
                return data.get("offset", 0)
    except Exception as e:
        logger.debug(f"Failed to load TG offset: {e}")
    return 0


@CollectorRegistry.register(MessageSourceType.TELEGRAM)
class TelegramCollector(BaseCollector):
    """Telegram消息收集器

    使用Bot API Long Polling获取消息
    支持群组和频道

    注意：使用独立线程轮询（避免 Windows pythonw.exe 下 asyncio 网络问题）
    """

    def __init__(
        self,
        bot_token: str,
        chat_id: int,
        user_ids: Optional[list[int]] = None,
        api_base: str = "https://api.telegram.org",
        test_chat_id: int = 0,
        lark_mirror_webhook: str = "",
        name: str = "TG",
        trading_mode: str = "test",
    ):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.user_ids = user_ids or []
        self.api_base = api_base
        self.test_chat_id = test_chat_id  # 测试群，消息走Mock执行器
        self.lark_mirror_webhook = lark_mirror_webhook  # TG消息镜像到Lark
        self.name = name
        self.trading_mode = trading_mode

        self._running = False
        # 从持久化文件恢复 offset，避免重启后重复拉取
        self._last_update_id: int = _load_offset(chat_id)
        self._start_time: Optional[float] = None
        self._user_names: dict[int, str] = {}

        # 线程轮询：将消息放入队列，async poll_messages 从队列取出
        self._message_queue: Queue = Queue()
        self._poll_thread: Optional[threading.Thread] = None
        self._first_409: bool = True
        self._chat_name: str = ""  # fetched from API at startup, for dashboard display

        # Proxy support: only TG_PROXY env var, to avoid affecting Lark/etc.
        proxy_url = os.environ.get("TG_PROXY", "").strip()
        self._session = requests.Session()
        self._lark_session = requests.Session()  # no proxy — Lark mirror must go direct
        if proxy_url:
            self._session.proxies = {"http": proxy_url, "https": proxy_url}
            logger.info(f"TG collector using proxy: {proxy_url}")

    @property
    def source_type(self) -> MessageSourceType:
        return MessageSourceType.TELEGRAM

    @property
    def source_name(self) -> str:
        return "Telegram"

    def _get_api_url(self, method: str) -> str:
        return f"{self.api_base}/bot{self.bot_token}/{method}"

    def _reset_session(self) -> None:
        """Close stale session and create a fresh one (forces new TCP connections)."""
        try:
            self._session.close()
        except Exception:
            pass
        self._session = requests.Session()
        proxy_url = os.environ.get("TG_PROXY", "").strip()
        if proxy_url:
            self._session.proxies = {"http": proxy_url, "https": proxy_url}

    def _call_api_sync(self, method: str, params: dict = None) -> dict:
        """同步调用 Telegram API"""
        url = self._get_api_url(method)
        response = self._session.post(url, json=params or {}, timeout=15)
        response.raise_for_status()
        return response.json()

    def _mirror_to_lark(
        self,
        content: str,
        sender_name: str,
        is_channel: bool,
        is_edit: bool,
        msg_date: int,
    ) -> None:
        """将 TG 消息镜像到 Lark webhook"""
        try:
            kind = "频道" if is_channel else "群聊"
            if is_edit:
                kind += "/编辑"
            time_str = datetime.fromtimestamp(msg_date, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            payload = {
                "msg_type": "interactive",
                "card": {
                    "header": {
                        "title": {"tag": "plain_text", "content": f"📩 TG {kind}: {sender_name}"},
                        "template": "blue",
                    },
                    "elements": [
                        {"tag": "div", "text": {"tag": "lark_md", "content": f"**时间**: {time_str}"}},
                        {"tag": "hr"},
                        {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                    ],
                },
            }
            self._lark_session.post(self.lark_mirror_webhook, json=payload, timeout=10)
        except Exception as e:
            logger.debug(f"TG mirror to Lark failed: {e}")

    def _poll_loop_thread(self) -> None:
        """后台线程：轮询 Telegram 并将消息放入队列"""
        self._first_409 = True  # track first conflict to use longer wait
        while self._running:
            try:
                params: dict = {
                    "limit": 100,
                    "timeout": 3,  # short-poll: max 3s delay (reduced from 30s)
                    "allowed_updates": [
                        "message",
                        "channel_post",
                        "edited_message",
                        "edited_channel_post",
                    ],
                }

                # 首轮不传 offset，与 Telegram 队列对齐（会拿到积压消息）
                # 之后用 offset 递增确认，避免重复消费
                if self._last_update_id > 0:
                    params["offset"] = self._last_update_id + 1

                logger.debug(f"TG: calling getUpdates (params={params})")
                result = self._call_api_sync("getUpdates", params)

                if not result.get("ok"):
                    logger.error(f"Telegram API error: {result}")
                    time.sleep(5)
                    continue

                updates = result.get("result", [])
                if updates:
                    logger.info(f"TG: getUpdates returned {len(updates)} updates")
                else:
                    logger.debug("TG: getUpdates returned 0 updates")

                for update in updates:
                    self._last_update_id = update.get("update_id", 0)
                    _save_offset(self.chat_id, self._last_update_id)

                    msg = update.get("message", {})
                    channel_post = update.get("channel_post", {})
                    edited_msg = update.get("edited_message", {})
                    edited_channel_post = update.get("edited_channel_post", {})

                    is_edit = False
                    if channel_post:
                        msg = channel_post
                        is_channel = True
                    elif msg:
                        is_channel = False
                    elif edited_channel_post:
                        msg = edited_channel_post
                        is_channel = True
                        is_edit = True
                    elif edited_msg:
                        msg = edited_msg
                        is_channel = False
                        is_edit = True
                    else:
                        logger.info(f"TG: update_id={update.get('update_id')}: not a message")
                        continue

                    chat = msg.get("chat", {})
                    chat_id = chat.get("id", 0)
                    # Accept messages from both real trading group and test group
                    accepted_chats = {self.chat_id}
                    if self.test_chat_id:
                        accepted_chats.add(self.test_chat_id)
                    if chat_id not in accepted_chats:
                        logger.info(f"TG: update_id={update.get('update_id')}: wrong chat_id {chat_id}")
                        continue

                    if is_channel:
                        sender_chat = msg.get("sender_chat", {})
                        sender_id = sender_chat.get("id", 0)
                        sender_name = sender_chat.get("title", str(sender_id))
                    else:
                        from_user = msg.get("from", {})
                        sender_id = from_user.get("id", 0)
                        sender_name = self._user_names.get(sender_id, str(sender_id))
                        if self.user_ids and sender_id not in self.user_ids:
                            logger.info(f"TG: update_id={update.get('update_id')}: user {sender_id} not in user_ids")
                            continue

                    content = msg.get("text", "")
                    if not content:
                        logger.info(f"TG: update_id={update.get('update_id')}: no text content")
                        continue

                    # 只处理启动后的消息：原 date 必须在 start_time 之后
                    # 编辑事件额外要求 edit_date 也在 start_time 之后（避免重复处理）
                    msg_date = msg.get("date", 0)
                    if self._start_time and msg_date < self._start_time:
                        logger.info(f"[skip-historical] TG ({'channel' if is_channel else 'group'}): {sender_name}: {content[:60]} (原消息在启动前)")
                        continue
                    if is_edit:
                        edit_date = msg.get("edit_date", 0)
                        if self._start_time and edit_date < self._start_time:
                            logger.info(f"[skip-historical] TG ({'channel' if is_channel else 'group'})/edit: {sender_name}: {content[:60]} (编辑在启动前)")
                            continue

                    kind = "channel" if is_channel else "group"
                    if is_edit:
                        kind += "/edit"
                    logger.info(f"Received from {self.source_name} ({kind}): {content[:50]}...")

                    reply_to = msg.get("reply_to_message", {}) or {}
                    reply_to_id = str(reply_to.get("message_id", "")) if reply_to else ""

                    message = Message(
                        message_id=str(msg.get("message_id", "")),
                        source_type=MessageSourceType.TELEGRAM,
                        chat_id=str(chat_id),
                        sender_id=str(sender_id),
                        sender_name=sender_name,
                        content=content,
                        timestamp=datetime.fromtimestamp(msg.get("date", 0), tz=timezone.utc),
                        reply_to_message_id=reply_to_id,
                        is_edit=is_edit,
                        source_name=self._chat_name or self.name,
                        collector_name=self.name,
                    )
                    self._message_queue.put(message)

                    # 镜像到 Lark（不影响交易链路）
                    if self.lark_mirror_webhook:
                        self._mirror_to_lark(
                            content=content,
                            sender_name=sender_name,
                            is_channel=is_channel,
                            is_edit=is_edit,
                            msg_date=msg.get("date", 0),
                        )

            except requests.HTTPError as e:
                self._reset_session()  # force fresh TCP connections
                if e.response is not None and e.response.status_code == 409:
                    wait = 90 if self._first_409 else 30
                    self._first_409 = False
                    logger.warning(
                        f"TG 409 Conflict: another poller active for this bot. "
                        f"Waiting {wait}s before retry."
                    )
                    time.sleep(wait)
                else:
                    logger.error(f"TG HTTP error ({e.response.status_code if e.response is not None else '?'}): {e}")
                    time.sleep(10)
            except Exception as e:
                self._session.close()
                logger.error(f"TG poll thread error: {e}")
                time.sleep(5)

    async def start(self) -> None:
        logger.info(f"Starting Telegram collector (chat={self.chat_id}, users={self.user_ids})")

        for user_id in self.user_ids:
            try:
                result = self._call_api_sync(
                    "getChatMember",
                    {"chat_id": self.chat_id, "user_id": user_id},
                )
                if result.get("ok"):
                    user = result.get("result", {}).get("user", {})
                    name = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
                    self._user_names[user_id] = name or str(user_id)
                    logger.info(f"Monitoring user: {self._user_names[user_id]} ({user_id})")
            except Exception as e:
                logger.warning(f"Could not get user info for {user_id}: {e}")
                self._user_names[user_id] = str(user_id)

        # Fetch chat/channel name from API for dashboard display
        try:
            chat_info = self._call_api_sync("getChat", {"chat_id": self.chat_id})
            if chat_info.get("ok"):
                chat = chat_info.get("result", {})
                self._chat_name = chat.get("title", "") or chat.get("first_name", "") or ""
                if self._chat_name:
                    logger.info(f"TG chat name: {self._chat_name}")
        except Exception:
            pass

        self._start_time = time.time()
        if self._last_update_id > 0:
            logger.info(f"Telegram collector restored offset to {self._last_update_id}")
        logger.info(f"Telegram collector ready, will filter messages before {self._start_time} (start_time)")

        self._running = True

        # 启动后台轮询线程
        self._poll_thread = threading.Thread(
            target=self._poll_loop_thread,
            name="TGPoll",
            daemon=True,
        )
        self._poll_thread.start()
        logger.info("TG poll thread started")

    async def stop(self) -> None:
        self._running = False
        if self._poll_thread:
            self._poll_thread.join(timeout=5)
        logger.info("Telegram collector stopped")

    def is_running(self) -> bool:
        return self._running

    async def poll_messages(self) -> list[Message]:
        """从队列中获取消息（非阻塞）"""
        messages = []
        while not self._message_queue.empty():
            try:
                messages.append(self._message_queue.get_nowait())
            except Empty:
                break
        return messages


class TelegramWebhookCollector(BaseCollector):
    """Telegram Webhook收集器（可选）

    如果有公网服务器，可以使用Webhook模式
    支持群组和频道
    """

    def __init__(
        self,
        bot_token: str,
        chat_id: int,
        user_ids: Optional[list[int]] = None,
        test_chat_id: int = 0,
        name: str = "TG",
        trading_mode: str = "test",
    ):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.test_chat_id = test_chat_id
        self.user_ids = user_ids or []
        self._running = False
        self._start_time: Optional[float] = None
        self._user_names: dict[int, str] = {}
        self._chat_name: str = ""
        self.name = name
        self.trading_mode = trading_mode

    @property
    def source_type(self) -> MessageSourceType:
        return MessageSourceType.TELEGRAM

    @property
    def source_name(self) -> str:
        return "Telegram (Webhook)"

    async def start(self) -> None:
        self._start_time = time.time()
        self._running = True

    async def stop(self) -> None:
        self._running = False

    def is_running(self) -> bool:
        return self._running

    async def poll_messages(self) -> list[Message]:
        """Webhook模式下不主动轮询"""
        return []

    def process_webhook_update(self, update_data: dict) -> Optional[Message]:
        """处理Webhook更新，支持群组和频道（含编辑事件）"""
        msg = (
            update_data.get("message", {})
            or update_data.get("channel_post", {})
            or update_data.get("edited_channel_post", {})
            or update_data.get("edited_message", {})
        )
        is_channel = bool(update_data.get("channel_post") or update_data.get("edited_channel_post"))
        is_edit = bool(update_data.get("edited_message") or update_data.get("edited_channel_post"))

        if not msg:
            return None

        chat = msg.get("chat", {})
        chat_id = chat.get("id", 0)
        accepted_chats = {self.chat_id}
        if self.test_chat_id:
            accepted_chats.add(self.test_chat_id)
        if chat_id not in accepted_chats:
            return None

        if is_channel:
            sender_chat = msg.get("sender_chat", {})
            sender_id = sender_chat.get("id", 0)
            sender_name = sender_chat.get("title", str(sender_id))
        else:
            from_user = msg.get("from", {})
            sender_id = from_user.get("id", 0)
            sender_name = self._user_names.get(sender_id, str(sender_id))

            if self.user_ids and sender_id not in self.user_ids:
                return None

        content = msg.get("text", "")
        if not content:
            return None

        msg_date = msg.get("date", 0)
        if self._start_time and msg_date < self._start_time:
            logger.info(f"[skip-historical] TG webhook ({'channel' if is_channel else 'group'}): {sender_name}: {content[:60]} (原消息在启动前)")
            return None
        if is_edit:
            edit_date = msg.get("edit_date", 0)
            if self._start_time and edit_date < self._start_time:
                logger.info(f"[skip-historical] TG webhook ({'channel' if is_channel else 'group'})/edit: {sender_name}: {content[:60]} (编辑在启动前)")
                return None

        reply_to = msg.get("reply_to_message", {}) or {}
        reply_to_id = str(reply_to.get("message_id", "")) if reply_to else ""
        return Message(
            message_id=str(msg.get("message_id", "")),
            source_type=MessageSourceType.TELEGRAM,
            chat_id=str(chat_id),
            sender_id=str(sender_id),
            sender_name=sender_name,
            content=content,
            timestamp=datetime.fromtimestamp(msg.get("date", 0), tz=timezone.utc),
            reply_to_message_id=reply_to_id,
            is_edit=is_edit,
            source_name=self._chat_name or self.name,
            collector_name=self.name,
        )
