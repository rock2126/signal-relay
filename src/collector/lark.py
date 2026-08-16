"""飞书/Lark消息收集器

使用 lark-oapi SDK 的 WebSocket 长连接模式接收事件。
参考文档: https://open.larksuite.com/document/ukTMukTMukTM/uETO1YjLxkTN24SM5UjN

支持两种接收模式：
1. WebSocket (推荐): 使用 SDK 长连接，无需公网域名
2. Webhook: 需要公网服务器，飞书主动推送 HTTP 请求
"""

import asyncio
import hashlib
import json
import time
import threading
from base64 import b64decode
from datetime import datetime
from typing import Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from loguru import logger

from lark_oapi.ws.client import Client
from lark_oapi.event.dispatcher_handler import EventDispatcherHandlerBuilder
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1
from lark_oapi.core.enum import LogLevel
from lark_oapi.core.const import LARK_DOMAIN  # 国际版域名

from .base import BaseCollector, Message, MessageSourceType, CollectorRegistry


@CollectorRegistry.register(MessageSourceType.LARK)
class LarkCollector(BaseCollector):
    """飞书消息收集器

    支持两种接收模式：
    1. WebSocket (推荐): 使用 lark-oapi SDK 长连接，无需公网域名
    2. Webhook: 需要公网服务器，飞书主动推送 HTTP 请求

    WebSocket 模式下，SDK 内部管理连接，事件通过 asyncio.Queue 传递。
    """

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        verification_token: str = "",
        encrypt_key: str = "",
        chat_id: str = "",
        user_ids: list[str] = None,
        mode: str = "websocket",  # websocket / webhook
        name: str = "Lark",
        trading_mode: str = "test",
    ):
        self.app_id = app_id
        self.app_secret = app_secret
        self.verification_token = verification_token
        self.encrypt_key = encrypt_key
        self.chat_id = chat_id
        self.user_ids = user_ids or []
        self.mode = mode
        self.name = name
        self.trading_mode = trading_mode

        self._running = False
        self._ws_client: Optional[Client] = None
        self._ws_thread: Optional[threading.Thread] = None
        self._message_queue: asyncio.Queue = asyncio.Queue()
        self._user_name_cache: dict[str, str] = {}
        self._chat_name: str = ""  # fetched from API at startup, for dashboard display

    @property
    def source_type(self) -> MessageSourceType:
        return MessageSourceType.LARK

    @property
    def source_name(self) -> str:
        return "Lark/飞书"

    def _fetch_chat_name(self, chat_id: str) -> str:
        """Fetch Lark chat name via API (called in thread to avoid blocking event loop)."""
        import requests as _requests
        token_url = "https://open.larksuite.com/open-apis/auth/v3/tenant_access_token/internal"
        token_resp = _requests.post(token_url, json={
            "app_id": self.app_id, "app_secret": self.app_secret
        }, timeout=10)
        if token_resp.status_code == 200:
            token = token_resp.json().get("tenant_access_token", "")
            if token:
                info_url = f"https://open.larksuite.com/open-apis/im/v1/chats/{chat_id}"
                info_resp = _requests.get(info_url, headers={
                    "Authorization": f"Bearer {token}"
                }, timeout=10)
                if info_resp.status_code == 200:
                    chat_data = info_resp.json().get("data", {})
                    name = chat_data.get("name", "")
                    if name and name != chat_id:
                        return name
        return ""  # API failed, fall back to config name

    def _handle_message_event(self, event: P2ImMessageReceiveV1) -> None:
        """处理接收到的消息事件（SDK回调）"""
        try:
            sender = event.event.sender
            message = event.event.message

            sender_id = sender.sender_id.open_id if sender.sender_id else ""
            chat_id = message.chat_id if message else ""

            # 过滤群（未配置 chat_id 则不过滤）
            if self.chat_id and chat_id != self.chat_id:
                logger.info(
                    f"Lark: ignored message from chat_id={chat_id!r} "
                    f"(LARK_CHAT_ID expects {self.chat_id!r})"
                )
                return

            # 过滤发送者（未配置 user_ids 则不过滤）
            if self.user_ids and sender_id not in self.user_ids:
                logger.info(
                    f"Lark: ignored message from sender open_id={sender_id!r} "
                    f"(not in LARK_USER_IDS list)"
                )
                return

            # 获取文本内容
            content_type = message.message_type if message else ""
            if content_type != "text":
                logger.info(f"Lark: ignored non-text message_type={content_type!r}")
                return

            content_json = message.content if message else "{}"
            try:
                if isinstance(content_json, str):
                    content_data = json.loads(content_json)
                else:
                    content_data = content_json
                content = content_data.get("text", "")
            except json.JSONDecodeError:
                content = str(content_json)

            if not content.strip():
                return

            # 获取用户名
            sender_name = self._user_name_cache.get(sender_id, sender_id)

            logger.info(f"Received from {self.source_name}: {content[:50]}...")

            # 创建Message对象并放入队列
            msg = Message(
                message_id=message.message_id if message else "",
                source_type=MessageSourceType.LARK,
                chat_id=chat_id,
                sender_id=sender_id,
                sender_name=sender_name,
                content=content,
                source_name=self._chat_name or self.name,
                collector_name=self.name,
                timestamp=datetime.fromtimestamp(
                    int(message.create_time if message else 0) / 1000
                ),
            )

            # 使用 call_soon_threadsafe 将消息放入 asyncio 队列
            try:
                loop = asyncio.get_running_loop()
                loop.call_soon_threadsafe(self._message_queue.put_nowait, msg)
            except RuntimeError:
                # 没有运行中的 loop，直接放入队列
                self._message_queue.put_nowait(msg)

        except Exception as e:
            logger.error(f"Handle message event error: {e}")

    async def start(self) -> None:
        """启动收集器"""
        if self.mode == "webhook":
            # Webhook 模式：只需标记运行状态，事件通过 HTTP 接口推送
            logger.info(f"Starting Lark collector (Webhook mode)")
            self._running = True
            return

        # Fetch chat name from API (offloaded to thread)
        if self.chat_id:
            try:
                self._chat_name = await asyncio.to_thread(self._fetch_chat_name, self.chat_id)
                if self._chat_name and self._chat_name != self.chat_id:
                    logger.info(f"Lark chat name: {self._chat_name}")
            except Exception:
                pass

        # WebSocket 模式
        logger.info(f"Starting Lark collector (WebSocket mode)")

        # 创建事件处理器
        def on_message_receive(event: P2ImMessageReceiveV1) -> None:
            self._handle_message_event(event)

        event_handler = EventDispatcherHandlerBuilder(
            encrypt_key=self.encrypt_key,
            verification_token=self.verification_token,
        ).register_p2_im_message_receive_v1(on_message_receive).build()

        # 创建 WebSocket 客户端
        self._ws_client = Client(
            app_id=self.app_id,
            app_secret=self.app_secret,
            log_level=LogLevel.INFO,
            event_handler=event_handler,
            auto_reconnect=True,
            domain=LARK_DOMAIN,  # 使用国际版域名 https://open.larksuite.com
        )

        # 在独立线程中启动 WebSocket 客户端（SDK的start是阻塞的）
        # SDK 模块在 import 时绑定 event loop；Python 3.12+ 在子线程必须显式创建新 loop
        def _run_ws():
            import lark_oapi.ws.client as _ws_mod
            _loop = asyncio.new_event_loop()
            asyncio.set_event_loop(_loop)
            _ws_mod.loop = _loop  # override module-level loop bound at import time
            self._ws_client.start()

        self._ws_thread = threading.Thread(
            target=_run_ws,
            name="LarkWSClient",
            daemon=True,  # 主线程退出时自动结束
        )
        self._ws_thread.start()
        # Only mark running after thread is confirmed started
        self._running = True
        logger.info("Lark WebSocket client thread started")

    async def stop(self) -> None:
        """停止收集器"""
        self._running = False
        # WebSocket 客户端在 daemon 线程中，会随主线程退出
        logger.info("Lark collector stopped")

    def is_running(self) -> bool:
        return self._running

    async def poll_messages(self) -> list[Message]:
        """轮询获取消息

        从 asyncio 队列获取事件
        """
        if not self._running:
            return []

        messages = []
        try:
            # 非阻塞获取所有可用消息
            while True:
                msg = self._message_queue.get_nowait()
                messages.append(msg)
        except asyncio.QueueEmpty:
            pass

        return messages

    # ==================== Webhook相关方法 ====================

    def verify_signature(
        self,
        timestamp: str,
        nonce: str,
        signature: str,
        body: str,
    ) -> bool:
        """验证飞书请求签名

        飞书签名算法：
        1. 拼接字符串：timestamp + nonce + encrypt_key（或verification_token） + body
        2. 计算 SHA256
        3. 与请求头中的 signature 比较

        参考：https://open.larksuite.com/document/ukTMukTMukTM/uYjNwUjL2YDM14iN2ATN
        """
        if not timestamp or not nonce or not signature:
            logger.warning("Missing signature parameters")
            return False

        # 时间戳校验（防重放攻击，允许5分钟误差）
        try:
            ts = int(timestamp)
            current_ts = int(time.time())
            if abs(current_ts - ts) > 300:  # 5分钟
                logger.warning(f"Timestamp expired: {ts}, current: {current_ts}")
                return False
        except ValueError:
            logger.warning(f"Invalid timestamp: {timestamp}")
            return False

        # 签名计算
        # Prefer encrypt_key if explicitly set (non-empty), otherwise use verification_token
        key = self.encrypt_key if self.encrypt_key else self.verification_token

        if not key:
            logger.warning("No encrypt_key or verification_token configured")
            return False

        # 拼接并计算签名
        sign_base = timestamp + nonce + key + body
        expected_signature = hashlib.sha256(sign_base.encode()).hexdigest()

        if signature != expected_signature:
            logger.warning(
                f"Signature mismatch. Expected: {expected_signature[:16]}..., "
                f"Got: {signature[:16]}..."
            )
            return False

        return True

    def decrypt_event(self, event_data: dict) -> dict:
        """解密加密的事件数据

        飞书官方加密方案：AES-256-CBC
        密钥 = SHA256(Encrypt Key 字符串)，密文 = Base64(iv[16] + ciphertext)，PKCS7 填充
        """
        if not self.encrypt_key:
            return event_data

        encrypt_data = event_data.get("encrypt")
        if not encrypt_data:
            return event_data

        try:
            key = hashlib.sha256(self.encrypt_key.encode()).digest()
            encrypted = b64decode(encrypt_data)
            iv = encrypted[:16]
            ciphertext = encrypted[16:]

            decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            padded = decryptor.update(ciphertext) + decryptor.finalize()
            decrypted = padded[: -padded[-1]]  # PKCS7 去填充

            return json.loads(decrypted.decode())

        except Exception as e:
            logger.error(f"Decrypt failed, discarding event: {e}")
            return None  # fail-closed: do not process unverifiable data

    def handle_webhook(self, event_data: dict) -> bool:
        """处理Webhook事件（Webhook模式专用）

        Args:
            event_data: 飞书推送的事件数据

        Returns:
            是否是有效消息
        """
        if event_data is None:
            return False  # decrypt failed, event discarded
        # URL验证
        if event_data.get("type") == "url_verification":
            return True

        # 解析事件并放入消息队列
        msg = self._parse_event_to_message(event_data)
        if msg:
            try:
                loop = asyncio.get_running_loop()
                loop.call_soon_threadsafe(self._message_queue.put_nowait, msg)
            except RuntimeError:
                self._message_queue.put_nowait(msg)
        return True

    def _parse_event_to_message(self, event_data: dict) -> Optional[Message]:
        """解析事件数据为Message

        支持两种格式：
        1. Webhook 格式：{"header": {...}, "event": {...}}
        2. Longpoll 格式：{"event": {...}, "event_id": "...", "event_type": "im.message.receive_v1"}
        """
        # 尝试获取事件类型
        event_type = event_data.get("event_type", "")
        if not event_type:
            # Webhook 格式
            header = event_data.get("header", {})
            event_type = header.get("event_type", "")

        if event_type != "im.message.receive_v1":
            logger.debug(f"Lark: skip event_type={event_type!r}")
            return None

        event = event_data.get("event", {})
        message = event.get("message", {})
        sender = event.get("sender", {})

        # 过滤群（未配置 chat_id 则不过滤，便于先验证能收到群消息）
        chat_id = message.get("chat_id", "")
        if self.chat_id and chat_id != self.chat_id:
            logger.info(
                f"Lark: ignored message from chat_id={chat_id!r} "
                f"(LARK_CHAT_ID expects {self.chat_id!r})"
            )
            return None

        # 过滤发送者（未配置 user_ids 则不过滤）
        sender_id = sender.get("sender_id", {}).get("open_id", "")

        # 如果配置了 user_ids，只接受列表中的用户
        if self.user_ids and sender_id not in self.user_ids:
            logger.info(
                f"Lark: ignored message from sender open_id={sender_id!r} "
                f"(not in LARK_USER_IDS list)"
            )
            return None

        # 获取文本内容
        content_type = message.get("message_type", "")
        if content_type != "text":
            logger.info(f"Lark: ignored non-text message_type={content_type!r}")
            return None

        content_json = message.get("content", "{}")
        try:
            if isinstance(content_json, str):
                content_data = json.loads(content_json)
            else:
                content_data = content_json
            content = content_data.get("text", "")
        except json.JSONDecodeError:
            content = str(content_json)

        if not content.strip():
            return None

        # 获取用户名
        sender_name = self._user_name_cache.get(sender_id, sender_id)

        logger.info(f"Received from {self.source_name}: {content[:50]}...")

        return Message(
            message_id=message.get("message_id", ""),
            source_type=MessageSourceType.LARK,
            chat_id=chat_id,
            sender_id=sender_id,
            sender_name=sender_name,
            content=content,
            source_name=self._chat_name or self.name,
            collector_name=self.name,
            timestamp=datetime.fromtimestamp(int(message.get("create_time", 0)) / 1000),
        )


class LarkWebhookHandler:
    """飞书Webhook处理器

    用于FastAPI路由处理
    """

    def __init__(self, collector: LarkCollector):
        self.collector = collector

    async def handle_request(
        self,
        timestamp: str,
        nonce: str,
        signature: str,
        body: str,
        event_data: dict,
    ) -> tuple[bool, Optional[str]]:
        """处理飞书Webhook请求

        Args:
            timestamp: 请求时间戳
            nonce: 随机字符串
            signature: 签名
            body: 原始请求体
            event_data: 解析后的JSON数据

        Returns:
            (是否成功, 响应内容)
        """
        # URL验证
        if event_data.get("type") == "url_verification":
            challenge = event_data.get("challenge", "")
            return True, challenge

        # 验证签名
        if not self.collector.verify_signature(timestamp, nonce, signature, body):
            logger.warning("Lark signature verification failed")
            return False, None

        # 解密（如果需要）
        event_data = self.collector.decrypt_event(event_data)

        # 处理事件
        self.collector.handle_webhook(event_data)

        return True, None