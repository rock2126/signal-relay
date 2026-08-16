"""可插拔上下文引擎

参考 Hermes Agent 的 ContextEngine 模式，将消息历史管理从简单 FIFO
改为可插拔策略。不同的引擎控制如何将历史消息注入到 LLM prompt。
"""

from abc import ABC, abstractmethod
import re
from typing import Optional


class ContextEngine(ABC):
    """上下文引擎抽象基类"""

    @property
    @abstractmethod
    def name(self) -> str: ...

    def build_context(
        self,
        messages: list[str],
        current_message: str,
        max_entries: int = 20,
    ) -> list[str]:
        """从消息历史中选择最相关的 N 条

        Returns:
            选择后的消息列表，用于注入 LLM prompt
        """
        ...


class FIFOContextEngine(ContextEngine):
    """FIFO 策略 — 简单截断，和现有行为一致"""

    @property
    def name(self) -> str:
        return "fifo"

    def build_context(
        self,
        messages: list[str],
        current_message: str,
        max_entries: int = 20,
    ) -> list[str]:
        return messages[-max_entries:] if len(messages) > max_entries else list(messages)


class RelevanceContextEngine(ContextEngine):
    """相关性策略 — 基于关键词匹配 + 时间衰减

    选择与当前消息最相关的历史消息，而不是简单的最新 N 条。
    """

    @property
    def name(self) -> str:
        return "relevance"

    def build_context(
        self,
        messages: list[str],
        current_message: str,
        max_entries: int = 20,
    ) -> list[str]:
        if not messages or len(messages) <= max_entries:
            return list(messages)

        # 提取当前消息的关键词
        keywords = self._extract_keywords(current_message)
        if not keywords:
            # 无法提取关键词时回退到 FIFO
            return messages[-max_entries:]

        # 计算每条历史的相关性分数
        scored = []
        total = len(messages)
        for idx, msg in enumerate(messages):
            keyword_overlap = self._keyword_overlap(msg, keywords)
            time_decay = (idx + 1) / total  # 越近的消息权重越高
            score = keyword_overlap * 2.0 + time_decay
            scored.append((score, idx))

        # 按分数排序，取 top-K
        scored.sort(key=lambda x: x[0], reverse=True)
        selected_indices = {i for _, i in scored[:max_entries]}

        # 按原始顺序返回（保持时间线）
        return [msg for i, msg in enumerate(messages) if i in selected_indices]

    def _extract_keywords(self, text: str) -> set[str]:
        """提取关键词（中文分词的简单实现：提取连续 2+ 字的词组 + 数字）"""
        keywords: set[str] = set()
        # 提取数字（价格、手数等）
        for m in re.findall(r'\d+\.?\d*', text):
            keywords.add(m)
        # 提取交易相关关键词
        trade_keywords = [
            "做多", "做空", "开多", "开空", "平仓", "全部平仓",
            "止损", "止盈", "SL", "TP", "现在多", "现在空",
            "买入", "卖出", "加仓", "减仓", "趋势", "顺势",
            "突破", "回调", "反弹", "支撑", "压力", "黄金",
            "BTC", "原油", "以太坊", "涨", "跌",
        ]
        for kw in trade_keywords:
            if kw.lower() in text.lower():
                keywords.add(kw)
        # 提取连续的中文字词（2-4 字）
        for m in re.findall(r'[\u4e00-\u9fff]{2,4}', text):
            keywords.add(m)
        return keywords

    def _keyword_overlap(self, message: str, keywords: set[str]) -> int:
        """计算消息与关键词的重叠数"""
        count = 0
        for kw in keywords:
            if kw.lower() in message.lower():
                count += 1
        return count


def create_context_engine(strategy: str) -> ContextEngine:
    """工厂函数：根据策略名创建上下文引擎"""
    engines = {
        "fifo": FIFOContextEngine,
        "relevance": RelevanceContextEngine,
    }
    engine_cls = engines.get(strategy, FIFOContextEngine)
    return engine_cls()
