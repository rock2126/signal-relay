"""LLM信号解析器 - 意图分析 + 规则提取"""

import json
import re
from datetime import datetime
from typing import Optional

from loguru import logger

from .base import BaseSignalParser, TradingSignal, SignalType, ParseStrategy, ParserRegistry
from .llm_client import LLMClient
from .rule_parser import RuleSignalParser


# LLM 意图分析 Prompt
# 只判断：是不是交易指令？什么类型？
INTENT_PROMPT = """你是一个交易信号识别助手。请判断以下消息是否是**明确的交易指令**。

{history_section}{learning_section}{skills_section}当前消息: {message}

可识别的指令类型：
- open_long: 开多仓（做多/买入/看涨/long/要涨/要涨了/来一波多）
- open_short: 开空仓（做空/卖出/看跌/short/要跌/要跌了/来一波空）
- close_long: 平多仓（多单平仓、多单减仓）
- close_short: 平空仓（空单平仓、空单减仓）
- close_all: 全部平仓或关仓（如"关仓"、"平仓"、"包赔单关仓"、带价格区间"关仓4543-4545"、"全部平仓"）
- set_stop_loss: 设置/修改止损
- set_take_profit: 设置/修改止盈
- cancel: 取消上一条交易指令（如"取消"、"已不符合进场条件"、"撤销"、"作废"）

注意：
1. 只处理明确的交易指令，讨论、分析、建议类消息返回 none
2. 以下是行情研判/讨论，不是交易指令，必须返回 none：
   - "目前行情判断震荡三角形偏多头" — 研判+等点位
   - "关键支撑4450～4460，上破4520由偏空转偏多头" — 技术分析
   - "目前的盘面还是以震荡为主，个人看法三个关键位置" — 个人观点
   - "准备到区间关注"、"准备等信号" — 准备/关注/等，不是执行
   - "给机会40-45区间会给新的指令" — "给机会"/"会给"是将来时
   - "小级别处于震荡上行，回调不一定" — 行情描述
   - "小级别下行通道这里判断为旗形整理的减速段" — 技术形态分析
   - "1小时三角形震荡底部，急速下跌，反弹强度够，不破低点再出高点形成N字反转" — 纯技术分析
   - "不要轻易做多"、"不要追单"、"课代表大家可以核对下持仓" — 非交易指令
   - 触发词返回 none：包含"准备"、"关注"、"等信号"、"给机会"、"会给指令"、"判断为"、"个人观点"、"个人看法"
   - 频道公告/说明类消息即使包含"取消"也返回 none：
     "大家中午好！本周主频道将…每日尽早提供包赔信号…实际出场或取消指令，请大家随时关注本频道的实时信息！" — 这是频道运营公告，不是交易指令
     "请注意关注群内消息"、"关注本频道"、"随时关注实时信息" — 提醒类，不是交易指令
   - 技术术语不触发：包含"旗形"、"三角形"、"通道"、"N字"、"减速段"、"震荡上行/下行"、"目前"、"小级别"的描述性消息
   - 核心原则：消息是"分析/描述/预判"而非"立即执行的交易命令" → none
3. "今天结束"、"复盘"等复盘类消息返回 none
4. 宁可返回 none 也不要误判：
   - "区间等4515-4505"、"点位等4498" — "等"表示等待，不是立即执行
   - 如果消息主要是分析/预判，即使提到了价格和方向，也返回 none
   - 只有明确的"做多"、"开多"、"买入"、"做空"、"开空"、"卖出"、"关仓"才算交易指令
5. 结合上下文判断：如果当前消息提到"止损调到X"、"加仓"等但没有指定品种，参考历史消息中最近的交易指令来推断关联的标的
6. 如果消息包含价格区间（如"关仓 4500-4505"），根据方向返回 close_long 或 close_short；若不带价格且无方向，返回 close_all
7. 口语化表达也算交易指令：如"黄金要涨了来一波" = open_long，"感觉要跌了空一下" = open_short
8. "取消"或"已不符合进场条件"这类消息 → 返回 cancel；不要误判为 close_all
   注意：仅在消息是明确的"取消上一条指令"时返回 cancel。若"取消"只是出现在公告/说明中（如"取消指令的类型包括"、"出场或取消指令"等频道规则说明），返回 none。
9. "减仓"表示部分平仓：
   - "额外信号4467减仓50%" → close_short（方向根据上下文，价格=4467，减仓比例=50%）
   - "额外信号4477-4467减仓50% 剩余50%止盈4425" → close_short + 后续修改止盈
   - "额外信号操作4467减仓50%" → close_short
   - 如果消息同时包含减仓和止盈修改，返回减仓对应的 action（close_short/close_long），止盈修改会在下一轮消息处理
10. 对于修改/平仓/取消类指令，要识别它关联的是哪个信号标签（target_tag）：
   - 如"额外单关仓"→ target_tag="额外信号"，因为"额外单"是对"额外信号"的简称
   - 如"额外信号止盈4460"→ target_tag="额外信号"
   - 如"包赔单关仓"→ target_tag="包赔信号"
   - 如"止损改4538"且上下文只有一条信号→ target_tag=""（留空，由系统自动匹配）
   - **关键：即使消息中没有明确标签（如裸"止损4488"、"止盈4462"），也要根据历史消息推断 target_tag**：
     * 如果最近历史中有"【额外信号】开仓"相关消息→ target_tag="额外信号"
     * 如果最近历史中有"【包赔信号】"相关消息→ target_tag="包赔信号"
     * 如果最近讨论的是某个信号的操作，优先关联最近提到的信号标签
   - 开仓类指令不需要 target_tag，留空即可

返回JSON格式：
{{"action": "open_long|open_short|close_long|close_short|close_all|set_stop_loss|set_take_profit|cancel|none", "confidence": 0.0-1.0, "target_tag": "关联的信号标签或空字符串"}}

只返回JSON，不要其他内容。"""


# LLM 结构化参数提取 Prompt（仅当正则提取不到关键参数时作为回退）
PARAM_EXTRACT_PROMPT = """从以下交易消息中提取数字参数，返回严格的 JSON。

消息：{message}
已知意图：{action}

你需要提取以下字段（只提取消息中明确出现的数字，不要推测）：
- entry_price: 入场价格（单个数字或者 "开仓价格：1234" / "入场：1234" 后的数字）
- entry_low: 入场区间下限
- entry_high: 入场区间上限
- stop_loss: 止损价（"止损：1234" 或 "止损 1234" 后的数字）
- take_profit: 止盈价（"止盈：1234" 或 "止盈 1234" 后的数字）
- amount: 手数/数量

规则：
1. 只返回消息中明确写出的数字，没有则填 null
2. 区间如 "4795.5-4803" → entry_low=4795.5, entry_high=4803
3. "止损："后面的数字是 stop_loss，"止盈："后面的数字是 take_profit
4. "开仓价格："、"入场价："、"开单价："后面的数字是 entry_price
5. 不要返回任何解释文字

返回 JSON：
{{"entry_price": null, "entry_low": null, "entry_high": null, "stop_loss": null, "take_profit": null, "amount": null}}"""


def _find_range(
    text: str,
    label_pattern: str,
    *,
    extra_flags: int = 0,
) -> Optional[tuple[float, float]]:
    """在某个"标签"后紧跟的"数-数"结构里抓区间

    示例：label_pattern=r"止盈" 匹配 "止盈 4795.5-4803"
    """
    pat = rf"{label_pattern}\s*[:：]?\s*(\d+\.?\d*)\s*[-~至到]\s*(\d+\.?\d*)"
    m = re.search(pat, text, re.IGNORECASE | extra_flags)
    if not m:
        return None
    lo, hi = float(m.group(1)), float(m.group(2))
    if lo > hi:
        lo, hi = hi, lo
    return lo, hi


def extract_prices(text: str) -> dict:
    """从消息文本中提取价格信息（规则提取层）

    扩展：
    - 支持"止盈 4795.5-4803"这类区间，保留 tp_low/tp_high，并以中点作为最终 take_profit
    - 支持"开仓价格 4796.5-4798.5"区间，输出 entry_low/entry_high
    """
    result: dict = {}

    # --- 止损：先抓区间再抓单值 ---
    sl_matched = False
    sl_range = _find_range(text, r"止损(?:价)?")
    if sl_range:
        result["sl_low"], result["sl_high"] = sl_range
        result["stop_loss"] = round((sl_range[0] + sl_range[1]) / 2, 4)
        sl_matched = True
    else:
        sl_patterns = [
            # 支持全角/半角冒号："止损：4816.00"
            r"止损(?:价|调到|改为|改到|到|放|看)?\s*[:：]?\s*(\d+\.?\d*)",
            r"sl\s*[:：]?\s*(\d+\.?\d*)",
            r"设(?:置|放)?一?\s*(\d+\.?\d*)\s*的止损",
        ]
        for pat in sl_patterns:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                result["stop_loss"] = float(m.group(1))
                sl_matched = True
                break

    # --- 止盈：同上 ---
    tp_matched = False
    tp_range = _find_range(text, r"止盈(?:价)?")
    if tp_range:
        result["tp_low"], result["tp_high"] = tp_range
        result["take_profit"] = round((tp_range[0] + tp_range[1]) / 2, 4)
        tp_matched = True
    else:
        tp_patterns = [
            r"止盈(?:价|调到|改为|改到|到|放|看)?\s*[:：]?\s*(\d+\.?\d*)",
            r"tp\s*[:：]?\s*(\d+\.?\d*)",
            r"设[置放]一个?\s*(\d+\.?\d*)\s*的止盈",
        ]
        for pat in tp_patterns:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                result["take_profit"] = float(m.group(1))
                tp_matched = True
                break

    # --- 开仓价：优先区间（"开仓价格 4796.5-4798.5" / 行首 "价格：4758-4760"） ---
    # 「价格」仅允许行首/换行后，避免命中「止损价格：」里的子串「价格：」
    entry_range = _find_range(
        text,
        r"(?:开仓价格?|入场(?:价)?|开单价格?|开仓区间|(?:^|[\r\n])\s*价格)",
        extra_flags=re.MULTILINE,
    )
    if entry_range:
        result["entry_low"], result["entry_high"] = entry_range
        result["entry_price"] = round((entry_range[0] + entry_range[1]) / 2, 4)
    else:
        # 单值入场
        open_price_patterns = [
            r"(?:现在多|做多|开多|买入|long|做多.*?|做多.*?入场)\s*(\d+\.?\d*)",
            r"(?:现在空|做空|开空|卖出|short|做空.*?入场)\s*(\d+\.?\d*)",
            r"(?:开仓价格?|开单价|入场(?:价|价格)?)\s*[:：]?\s*(\d+\.?\d*)",
            r"(?:多|空|入|买|卖)\s*(\d+\.?\d*)",
        ]
        for pat in open_price_patterns:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                result["entry_price"] = float(m.group(1))
                break

        # 兜底：裸区间（"关仓 4500-4505"这类场景保留老语义）
        # 只在 sl/tp 都没匹配到时才走此分支，避免把"止盈 4795.5-4803"的区间误归成 entry
        if "entry_price" not in result and not sl_matched and not tp_matched:
            range_m = re.search(r"(\d+\.?\d*)\s*[-~]\s*(\d+\.?\d*)", text)
            if range_m:
                lo, hi = float(range_m.group(1)), float(range_m.group(2))
                if lo > hi:
                    lo, hi = hi, lo
                result["entry_low"] = lo
                result["entry_high"] = hi
                result["entry_price"] = lo
                result["target_price"] = hi

    # --- 手数 ---
    amount_patterns = [
        r"(?:手|lot|volume|数量)\s*(\d+\.?\d*)",
        r"(\d+\.?\d*)\s*手",
    ]
    for pat in amount_patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            val = float(m.group(1))
            if 0.01 <= val <= 100:
                result["amount"] = val
                break

    # --- 减仓比例 ---
    m = re.search(r"减仓\s*(\d+)\s*%", text)
    if m:
        result["close_ratio"] = int(m.group(1)) / 100.0
    elif re.search(r"减仓", text):
        result["close_ratio"] = 1.0  # 无百分比 = 全平

    return result


# 取消指令关键词（用于 parser 前置 / LLM fallback）
CANCEL_KEYWORDS = [
    "取消", "撤销", "作废", "不做了", "不开了",
    "不符合进场", "不符合条件", "已不符合",
    "cancel", "abort",
]


def is_cancel_message(text: str) -> bool:
    """判断消息是否为取消指令（独立于 LLM，作为 fast-path）"""
    if not text:
        return False
    low = text.lower()
    for kw in CANCEL_KEYWORDS:
        if kw.lower() in low:
            return True
    return False


def extract_direction_hint(text: str) -> str:
    """从「把多单止盈调到 X」「取消空单」等句中提取 long/short，供 Session.resolve 消歧"""
    if not text:
        return ""
    low = text.lower()
    long_hit = bool(re.search(r"(多单|多头|做多(?:仓)?|多\s*仓|那笔多|这单多|平仓多)", low))
    short_hit = bool(re.search(r"(空单|空头|做空(?:仓)?|空\s*仓|那笔空|这单空|平仓空)", low))
    if long_hit and not short_hit:
        return "long"
    if short_hit and not long_hit:
        return "short"
    return ""


def extract_tag(text: str) -> str:
    """从消息中提取信号标签，如「额外信号」「包赔信号」「额外单」"""
    if not text:
        return ""
    m = re.search(r"[【\[](.+?)[】\]]", text)
    if m:
        tag = m.group(1).strip()
        if tag and len(tag) <= 15:
            return tag
    m = re.search(r"(额外[信号单]?|包赔[信号单]?|补充[信号单]?|修正[信号单]?)", text)
    if m:
        return m.group(1)
    return ""


def _needs_param_fallback(action: str, prices: dict) -> bool:
    """判断该意图的关键参数是否缺失（正则没提取到）"""
    if action == "set_stop_loss" and prices.get("stop_loss") is None:
        return True
    if action == "set_take_profit" and prices.get("take_profit") is None:
        return True
    return False


@ParserRegistry.register(ParseStrategy.LLM)
class LLMSignalParser(BaseSignalParser):
    """LLM意图分析 + 规则参数提取"""

    def __init__(
        self,
        llm_client: LLMClient,
        min_confidence: float = 0.7,
        fallback_parser: Optional[BaseSignalParser] = None,
    ):
        self.llm_client = llm_client
        self.min_confidence = min_confidence
        self.fallback_parser = fallback_parser

    @property
    def strategy(self) -> ParseStrategy:
        return ParseStrategy.LLM

    async def parse(
        self,
        message: str,
        timestamp: Optional[datetime] = None,
        history: Optional[list[str]] = None,
        learning_context: str = "",
        skills_context: str = "",
    ) -> TradingSignal:
        """LLM 判断意图 + 规则提取参数"""
        logger.info(f"LLM intent analysis: {message[:50]}...")

        # Format history section
        history_section = ""
        if history:
            history_lines = [f"[{i+1}] {msg}" for i, msg in enumerate(history)]
            history_section = "最近消息历史：\n" + "\n".join(history_lines) + "\n\n"

        # Format learning section
        learning_section = ""
        if learning_context:
            learning_section = learning_context + "\n\n"

        # Format skills section
        skills_section = ""
        if skills_context:
            skills_section = skills_context + "\n\n"

        try:
            # Step 1: LLM 意图分析
            prompt = INTENT_PROMPT.format(
                history_section=history_section,
                learning_section=learning_section,
                skills_section=skills_section,
                message=message,
            )
            result = await self.llm_client.chat_json(prompt)
            action = result.get("action", "none")
            confidence = result.get("confidence", 0.0)

            if not isinstance(action, str):
                action = "none"

            # Type-safe confidence
            if not isinstance(confidence, (int, float)):
                try:
                    confidence = float(confidence)
                except (ValueError, TypeError):
                    confidence = 0.0

            signal_type_map = {
                "open_long": SignalType.OPEN_LONG,
                "open_short": SignalType.OPEN_SHORT,
                "close_long": SignalType.CLOSE_LONG,
                "close_short": SignalType.CLOSE_SHORT,
                "close_all": SignalType.CLOSE_ALL,
                "set_stop_loss": SignalType.SET_STOP_LOSS,
                "set_take_profit": SignalType.SET_TAKE_PROFIT,
                "cancel": SignalType.CANCEL,
                "none": SignalType.NONE,
            }
            signal_type = signal_type_map.get(action, SignalType.NONE)
            if action not in signal_type_map:
                logger.warning(f"Unknown LLM action: {action}")
                signal_type = SignalType.NONE

            # 置信度检查
            if confidence < self.min_confidence and signal_type != SignalType.NONE:
                logger.info(f"Low confidence: {confidence} < {self.min_confidence}, skipping")
                signal_type = SignalType.NONE

            # 取消指令快速路径：LLM 没判出但规则能识别
            # 只有 LLM 置信度低时（<0.5）才用关键词覆盖，避免"取消指令"等元描述误判
            if signal_type == SignalType.NONE and is_cancel_message(message) and confidence < 0.5:
                signal_type = SignalType.CANCEL
                logger.info("Cancel keyword matched (fast-path with low confidence), override LLM NONE -> CANCEL")

            # Step 2: 规则提取参数
            prices = extract_prices(message)

            # Step 2.5: LLM 参数回退 — 正则没提取到关键参数时，用 LLM 结构化补
            if signal_type != SignalType.NONE and _needs_param_fallback(action, prices):
                llm_prices = await self._llm_extract_params(message, action)
                if llm_prices:
                    filled = []
                    for key, value in llm_prices.items():
                        if value is not None and prices.get(key) is None:
                            prices[key] = value
                            filled.append(key)
                    if filled:
                        logger.info(f"LLM param fallback filled: {filled}")

            if signal_type == SignalType.NONE:
                if action not in signal_type_map:
                    reason = f"LLM: unknown action '{action}'"
                elif action != "none":
                    reason = f"LLM: low confidence {confidence:.2f} < {self.min_confidence}"
                else:
                    reason = "LLM: not a trading instruction"
                if action == "none" and self.fallback_parser and confidence < self.min_confidence:
                    fallback_signal = await self.fallback_parser.parse(
                        message, timestamp, history=history
                    )
                    if fallback_signal.signal_type != SignalType.NONE:
                        logger.info("LLM returned none, but rule parser found a signal")
                        return fallback_signal
                return TradingSignal(
                    signal_type=SignalType.NONE,
                    raw_message=message,
                    timestamp=timestamp,
                    reason=reason,
                )

            dh = ""
            # Prefer LLM semantic target_tag over regex extraction
            tag = (result.get("target_tag", "") or "").strip()
            if not tag:
                tag = extract_tag(message)
            if signal_type in (
                SignalType.SET_STOP_LOSS,
                SignalType.SET_TAKE_PROFIT,
                SignalType.CANCEL,
            ):
                dh = extract_direction_hint(message)

            return TradingSignal(
                signal_type=signal_type,
                entry_price=prices.get("entry_price"),
                target_price=prices.get("target_price"),
                stop_loss=prices.get("stop_loss"),
                take_profit=prices.get("take_profit"),
                amount=prices.get("amount"),
                entry_low=prices.get("entry_low"),
                entry_high=prices.get("entry_high"),
                tp_low=prices.get("tp_low"),
                tp_high=prices.get("tp_high"),
                sl_low=prices.get("sl_low"),
                sl_high=prices.get("sl_high"),
                raw_message=message,
                timestamp=timestamp,
                confidence=confidence,
                reason=f"LLM intent: {action}",
                direction_hint=dh,
                tag_hint=tag,
                close_ratio=prices.get("close_ratio", 0.0),
            )

        except Exception as e:
            logger.error(f"LLM parse failed: {e}")
            if self.fallback_parser:
                logger.info("Falling back to rule parser")
                return await self.fallback_parser.parse(message, timestamp, history=history)
            return TradingSignal(
                signal_type=SignalType.NONE,
                raw_message=message,
                timestamp=timestamp,
                reason=f"Parse error: {str(e)}",
            )

    async def _llm_extract_params(self, message: str, action: str) -> dict | None:
        """当正则提取不到关键参数时，用 LLM 做结构化参数提取

        返回 dict 或 None（LLM 调用失败时）
        """
        try:
            prompt = PARAM_EXTRACT_PROMPT.format(message=message, action=action)
            result = await self.llm_client.chat_json(prompt)

            # 白名单过滤：只保留已知字段
            known_keys = {
                "entry_price", "entry_low", "entry_high",
                "stop_loss", "take_profit", "amount",
            }
            cleaned = {}
            for key in known_keys:
                val = result.get(key)
                if val is not None:
                    try:
                        cleaned[key] = float(val)
                    except (TypeError, ValueError):
                        pass
            return cleaned if cleaned else None

        except Exception as e:
            logger.warning(f"LLM param extraction failed: {e}")
            return None
