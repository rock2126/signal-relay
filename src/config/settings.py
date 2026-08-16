"""配置管理模块"""

import logging
import os
import re
from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, model_validator
from dotenv import load_dotenv

logger = logging.getLogger(__name__)


# ==================== 消息源配置 ====================

class TelegramSourceConfig(BaseModel):
    """Telegram消息源配置"""
    name: str = "TG"
    enabled: bool = True
    trading_mode: str = "test"  # "test" = 模拟执行, "live" = 实盘执行
    bot_token: str = ""
    chat_id: int = 0
    user_ids: list[int] = []  # 监控多个用户ID
    test_chat_id: int = 0  # 测试群chat_id，该群消息走Mock执行器
    lark_mirror_webhook: str = ""  # TG消息镜像到Lark webhook URL（空=不开启）

    @model_validator(mode="after")
    def _mirror_webhook_env_fallback(self) -> "TelegramSourceConfig":
        """config 里 TG_MIRROR_WEBHOOK_URL 为空时，兼容旧环境变量 TG_MIRROR_WEBHOOK。"""
        if self.lark_mirror_webhook.strip():
            return self
        alt = os.getenv("TG_MIRROR_WEBHOOK", "").strip()
        if alt:
            return self.model_copy(update={"lark_mirror_webhook": alt})
        return self


class LarkSourceConfig(BaseModel):
    """飞书消息源配置"""
    name: str = "Lark"
    enabled: bool = False
    trading_mode: str = "test"  # "test" = 模拟执行, "live" = 实盘执行
    app_id: str = ""
    app_secret: str = ""
    verification_token: str = ""
    encrypt_key: str = ""
    chat_id: str = ""
    user_ids: list[str] = []  # 监控多个用户ID
    mode: str = "websocket"  # websocket / webhook


class MessageSourceConfig(BaseModel):
    """消息源配置"""
    telegram: list[TelegramSourceConfig] = []
    lark: list[LarkSourceConfig] = []


# ==================== 解析器配置 ====================

class LLMParserConfig(BaseModel):
    """LLM解析器配置"""
    provider: str = "openai"
    model: str = "gpt-4o-mini"
    api_key: str = ""
    base_url: Optional[str] = None


class RuleParserConfig(BaseModel):
    """规则解析器配置"""
    open_long_rules: list[str] = []
    open_short_rules: list[str] = []
    close_rules: list[str] = []
    close_all_rules: list[str] = []


class ParserConfig(BaseModel):
    """解析器配置"""
    strategy: str = "llm"  # rule / llm
    llm: LLMParserConfig = LLMParserConfig()
    rule: RuleParserConfig = RuleParserConfig()
    min_confidence: float = 0.7


# ==================== 执行器配置 ====================

class BifuExecutorConfig(BaseModel):
    """Bifu执行器配置"""
    enabled: bool = True
    # 生产一般为 https://bifu.co；联调用 https://bifu.dev 等测试站
    base_url: str = "https://bifu.co"
    default_symbol: str = "XAU-USDT"
    leverage: int = 1
    default_amount: float = 1.0


class MT5ExecutorConfig(BaseModel):
    """MT5执行器配置"""
    enabled: bool = False
    login: int = 0
    password: str = ""
    server: str = ""
    symbol: str = "XAUUSD"
    default_amount: float = 0.02
    # GUI 模式（Mac/Linux）
    gui_mode: bool = True
    # Docker bridge mode for macOS (siliconmetatrader5)
    docker_bridge: bool = False
    # MT5 magic number — identifies orders from this strategy
    magic: int = 234000
    # EA Bridge mode for macOS (native MT5 via MQL5 EA, file-based protocol)
    ea_bridge: bool = False
    ea_bridge_dir: str = ""  # 留空自动检测 Wine MQL5/Files 路径
    # Manager API mode — 经 mt5-manager-api HTTP 服务直连自家 MT5 服务器，无需终端
    manager_api: bool = False
    manager_api_url: str = ""    # 如 http://mt-manager-api:8080
    manager_api_token: str = ""  # X-Internal-Token（服务端 AUTH_ENABLED 时必填）


class ExecutorConfig(BaseModel):
    """执行器配置"""
    default_exchange: str = "bifu"  # bifu / mt5
    bifu: BifuExecutorConfig = BifuExecutorConfig()
    mt5: MT5ExecutorConfig = MT5ExecutorConfig()
    # 浏览器配置
    headless: bool = False
    user_data_dir: str = "./browser_state"
    timeout: int = 30000


# ==================== 交易配置 ====================

class TradingConfig(BaseModel):
    """交易配置"""
    strict_time_window: bool = False
    trading_hours: list[int] = [12, 16, 20]  # 交易时段
    window_duration: int = 1  # 每个时段持续小时数
    max_amount_per_trade: float = 10000
    max_trades_per_day: int = 50  # 每日最大交易次数
    min_trade_interval_seconds: int = 30  # 最小交易间隔（秒）
    initial_balance: float = 0  # 账户初始净值（用于计算净值率 = 现值/初值，0 = 不显示）

    # === 下单价格门控与 Pending 订单 ===
    # 当前价在区间内 → 直接市价；超出区间 → 走 MT5 native pending 订单
    pending_ttl_seconds: int = 3600  # pending 单 TTL（默认 60 分钟），到期自动取消
    # 在区间内的容忍度（给区间略加 buffer，避免 tick 抖动导致频繁走 pending 分支）
    entry_range_tolerance: float = 0.0  # 0 = 严格区间

    # === 持仓冲突策略 ===
    # skip：已有同向或反向持仓时跳过开仓（最保守）
    # reverse：已有同向 → 跳过；仅有反向 → 先平反向仓再开新仓
    # allow_hedge（默认）：允许双向持仓与同向加仓（券商需支持对冲）
    conflict_policy: str = "allow_hedge"

    # === SL/TP 守卫 ===
    # 开仓若缺 SL/TP 且正则兜底也提取不到 → 走 risky 告警，不开仓
    require_sl_tp_on_open: bool = False  # true = 强制止损止盈（缺SL/TP拒绝开仓）
    # SL/TP 挂单失败后的最大 retry 次数（broker stops_level 偶发）
    sl_tp_attach_retries: int = 2


# ==================== 服务配置 ====================

class WorkerRegistryEntry(BaseModel):
    """Single worker entry in the Gateway workers registry."""
    worker_id: str
    api_key: str
    status: Literal["active", "disabled"] = "active"
    created_at: str = ""


class GatewayConfig(BaseModel):
    """Gateway 广播管理配置（mode=gateway 时生效）"""
    broadcast_secret: str = ""      # HMAC-SHA256 签名密钥（空=不验签，仅本地测试）
    signal_backlog: int = 200       # 内存保留最近 N 条信号，供重连 replay
    workers: list[WorkerRegistryEntry] = []  # per-worker API keys


class ServerConfig(BaseModel):
    """服务器配置"""
    host: str = "0.0.0.0"
    port: int = 8080
    public_url: str = ""  # optional, used for magic link URL generation


class LoggingConfig(BaseModel):
    """日志配置"""
    level: str = "INFO"
    file: str = "./logs/relay.log"


class NotificationConfig(BaseModel):
    """通知配置"""
    enabled: bool = False
    # Lark 通知配置
    lark_webhook_url: str = ""
    lark_app_id: str = ""
    lark_app_secret: str = ""
    lark_chat_id: str = ""


# ==================== Agent 配置 ====================

class AgentConfig(BaseModel):
    """Agent 配置"""
    experimental_pipeline: bool = False  # Pipeline 实验性开关（默认 false）


# ==================== 学习循环配置 ====================

class LearningConfig(BaseModel):
    """闭环学习循环配置"""
    enabled: bool = False
    memory_file: str = "~/.relay/trade_memory.jsonl"
    seed_file: str = ""  # 空字符串时使用内置默认路径（src/agent/learning_seeds.json）
    max_records: int = 500
    max_consecutive_failures: int = 2  # 学习模式连续失败 N 次即熔断该模式


# ==================== 上下文引擎配置 ====================

class ContextConfig(BaseModel):
    """上下文引擎配置"""
    strategy: str = "fifo"  # fifo / relevance
    max_entries: int = 20


# ==================== Skill 配置 ====================

class SkillsConfig(BaseModel):
    """Skill 系统配置"""
    enabled: bool = True
    skills_dir: str = "./src/agent/skills"


# ==================== Gateway / Worker 配置 ====================

class WorkerConfig(BaseModel):
    """Worker 连接 Gateway 的配置（mode=worker 时生效）"""
    gateway_url: str = ""           # e.g. https://gateway.relay.io
    api_key: str = ""               # 服务商颁发，每客户唯一
    worker_id: str = ""             # 可选，用于 Gateway 管理后台显示
    broadcast_secret: str = ""      # 与 Gateway 相同的签名密钥


class WorkerSourceConfig(BaseModel):
    """Worker 端对每个信号源的本地行为控制（持久化到 config.worker.yaml source_rules）"""
    # status: "disabled" = 停用, "test" = 启用(测试), "live" = 启用(实盘)
    status: Literal["disabled", "test", "live"] = "test"

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_fields(cls, data):
        """Backward compat: convert old enabled(trading_mode) format to status."""
        if isinstance(data, dict):
            if "status" in data:
                return data
            enabled = data.get("enabled", True)
            trading_mode = data.get("trading_mode", "test")
            if enabled is False:
                data["status"] = "disabled"
            elif trading_mode == "live":
                data["status"] = "live"
            else:
                data["status"] = "test"
        return data


# ==================== 主配置 ====================

class Settings(BaseModel):
    """主配置"""
    message_sources: MessageSourceConfig = MessageSourceConfig()
    parser: ParserConfig = ParserConfig()
    executor: ExecutorConfig = ExecutorConfig()
    trading: TradingConfig = TradingConfig()
    agent: AgentConfig = AgentConfig()
    learning: LearningConfig = LearningConfig()
    context: ContextConfig = ContextConfig()
    skills: SkillsConfig = SkillsConfig()
    server: ServerConfig = ServerConfig()
    logging: LoggingConfig = LoggingConfig()
    notification: NotificationConfig = NotificationConfig()
    mode: str = "worker"            # gateway | worker
    gateway: GatewayConfig = GatewayConfig()
    worker: WorkerConfig = WorkerConfig()
    source_rules: dict[str, WorkerSourceConfig] = {}


def replace_env_vars(obj):
    """递归替换环境变量，支持 ${VAR} 和 ${VAR:default} 格式"""
    import json

    if isinstance(obj, dict):
        return {k: replace_env_vars(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [replace_env_vars(item) for item in obj]
    elif isinstance(obj, str) and obj.startswith("${") and obj.endswith("}"):
        # 提取变量名和默认值
        inner = obj[2:-1]

        # 支持 ${VAR:default} 格式
        if ":" in inner:
            parts = inner.split(":", 1)
            env_var = parts[0]
            default = parts[1]
        else:
            env_var = inner
            default = None

        # 获取环境变量
        value = os.getenv(env_var)

        # 空字符串视为未设置，使用默认值
        if value == "" and default is not None:
            value = None

        if value is not None:
            # 尝试解析为列表（如 "[1, 2, 3]" 或 "1,2,3"）
            if value.startswith("[") and value.endswith("]"):
                try:
                    return json.loads(value)
                except json.JSONDecodeError:
                    pass
            elif "," in value:
                # 支持逗号分隔的列表
                items = [item.strip() for item in value.split(",")]
                # 尝试转换为整数
                try:
                    return [int(item) for item in items if item]
                except ValueError:
                    return items

            # 尝试转换类型（支持多种布尔值写法）
            _truthy = {"true", "yes", "1", "on"}
            _falsy = {"false", "no", "0", "off"}
            if value.lower() in _truthy:
                return True
            elif value.lower() in _falsy:
                return False
            elif value.isdigit() or (value.startswith("-") and value[1:].isdigit()):
                return int(value)
            try:
                return float(value)
            except ValueError:
                pass
            return value
        elif default is not None:
            # 返回默认值
            if default == "":
                return ""
            elif default.lower() == "true":
                return True
            elif default.lower() == "false":
                return False
            elif default.isdigit() or (default.startswith("-") and default[1:].isdigit()):
                return int(default)
            try:
                return float(default)
            except ValueError:
                pass
            return default
        else:
            # 必填变量不存在
            raise ValueError(f"Environment variable not found: {env_var}")

    return obj


def load_settings(config_path: str = "configs/config.worker.yaml") -> Settings:
    """加载配置文件。根据配置文件名自动加载匹配的 .env 文件。

    命名约定：
      configs/config.gateway.yaml  →  configs/.env.gateway
      configs/config.worker.yaml   →  configs/.env.worker
    """
    config_file = Path(config_path)
    if not config_file.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    # 自动检测角色并加载匹配的 .env 文件
    match = re.search(r"\.(gateway|worker)\.", config_file.name)
    role = match.group(1) if match else None
    env_path = Path("configs") / f".env.{role}" if role else Path(".env")
    if env_path.exists():
        load_dotenv(env_path)
        logger.info(f"Loaded env from {env_path}")

    with open(config_file, "r", encoding="utf-8") as f:
        raw_config = yaml.safe_load(f)

    config = replace_env_vars(raw_config)
    return Settings(**config)