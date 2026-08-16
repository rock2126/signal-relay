"""闭环学习循环 — 记录解析结果与交易结果的关联，自动改进 LLM prompt

参考 Hermes Agent 的自改进闭环：
  消息 → 解析 → 执行 → 记录结果 → 下次解析时注入学习上下文
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

from loguru import logger


@dataclass
class ParseRecord:
    """单次解析+执行记录"""
    message: str
    predicted_action: str       # LLM 返回的 action
    confidence: float
    actual_signal_type: str     # 执行后确认的信号类型
    trade_success: bool = False # 执行是否成功
    execution_error: str = ""   # 如果失败，什么错误
    timestamp: str = ""
    source: str = ""            # telegram/lark
    record_id: str = ""         # 用于更新

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        if not self.record_id:
            self.record_id = f"{int(time.time() * 1000)}_{hash(self.message) & 0xFFFFFF:x}"


class LearningCircuitBreaker:
    """学习层熔断 — 按 (action, error_pattern) 组合熔断

    连续失败 2 次即熔断该模式，成功后自动解冻。
    不影响系统运行，仅控制学习上下文的注入。
    """

    def __init__(self, max_consecutive: int = 2):
        self.max_consecutive = max_consecutive
        self._failure_streaks: dict[str, int] = {}
        self._frozen_patterns: set[str] = set()

    def _make_key(self, action: str, error_pattern: str) -> str:
        return f"{action}:{error_pattern[:50]}"

    def on_success(self, action: str, error_pattern: str = "") -> None:
        """交易成功，重置该 action 的所有失败计数并解冻"""
        # 清除该 action 下所有 error_pattern 的失败计数
        prefix = f"{action}:"
        for key in list(self._failure_streaks):
            if key.startswith(prefix):
                del self._failure_streaks[key]
        # 解冻该 action 下所有熔断模式
        self._frozen_patterns = {p for p in self._frozen_patterns if not p.startswith(prefix)}

    def on_failure(self, action: str, error_reason: str) -> list[str]:
        """交易失败，返回告警消息列表（触发熔断时）"""
        key = self._make_key(action, error_reason)
        self._failure_streaks[key] = self._failure_streaks.get(key, 0) + 1
        if self._failure_streaks[key] >= self.max_consecutive:
            self._frozen_patterns.add(key)
            return [f"学习模式 {key} 已连续失败 {self._failure_streaks[key]} 次，已熔断"]
        return []

    def is_frozen(self, action: str, error_pattern: str) -> bool:
        return self._make_key(action, error_pattern) in self._frozen_patterns


class TradeMemoryStore:
    """持久化存储"消息→解析→执行结果"的闭环记录

    存储格式：JSONL 文件，每行一条 ParseRecord
    支持：追加记录、查询失败/成功模式、构建学习上下文

    冷启动：首次运行时自动加载人工预标注的种子经验（learning_seeds.json），
    避免系统在零经验状态下拿真金白银试错。
    """

    def __init__(self, memory_file: str, max_records: int = 500, seed_file: str = "", max_consecutive_failures: int = 2):
        self.max_records = max_records
        self.memory_file = Path(os.path.expanduser(memory_file))
        self.memory_file.parent.mkdir(parents=True, exist_ok=True)
        self._last_record: Optional[ParseRecord] = None
        self._lock = threading.RLock()

        # 学习层熔断器
        self.learning_cb = LearningCircuitBreaker(max_consecutive=max_consecutive_failures)

        # 冷启动：首次运行加载种子经验
        self._init_seeds(seed_file)

    def _init_seeds(self, seed_file: str) -> None:
        """首次启动时加载人工预标注的种子经验"""
        if self.memory_file.exists() and self.memory_file.stat().st_size > 0:
            return  # 已有历史数据，不需要种子

        seed_path = Path(seed_file) if seed_file else Path(__file__).parent / "learning_seeds.json"
        if not seed_path.exists():
            logger.debug("TradeMemory: no seed file found, starting without seeds")
            return

        try:
            with open(seed_path, "r", encoding="utf-8") as f:
                seeds = json.load(f)
            count = 0
            with open(self.memory_file, "w", encoding="utf-8") as f:
                for s in seeds:
                    record = ParseRecord(
                        message=s["message"],
                        predicted_action=s["predicted_action"],
                        confidence=s.get("confidence", 0.9),
                        actual_signal_type=s["actual_signal_type"],
                        trade_success=s.get("trade_success", False),
                        execution_error=s.get("execution_error", ""),
                        source=s.get("source", "seed"),
                        timestamp=s.get("timestamp", "2024-01-01 00:00:00"),  # 种子时间戳固定
                        record_id=f"seed_{s['predicted_action']}_{count}",
                    )
                    f.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")
                    count += 1
            logger.info(f"TradeMemory: loaded {count} seed records from {seed_path.name}")
        except (OSError, json.JSONDecodeError, KeyError) as e:
            logger.warning(f"TradeMemory: failed to load seed file: {e}")

    def add_record(self, record: ParseRecord) -> str:
        """解析完成后调用，记录解析结果。返回 record_id 供后续按 id 更新"""
        with self._lock:
            self._last_record = record
            self._append_record(record)
        logger.debug(f"TradeMemory: added record {record.record_id} action={record.predicted_action}")
        return record.record_id

    def update_last_record(self, trade_success: bool, execution_error: str = "") -> None:
        """执行完成后调用，更新最后一条记录的执行结果"""
        with self._lock:
            if self._last_record is None:
                return
            record_id = self._last_record.record_id
            self._last_record.trade_success = trade_success
            self._last_record.execution_error = execution_error
            # 覆写最后一条记录（JSONL 不支持原地更新，追加修正版）
            self._append_record(self._last_record)
            logger.debug(f"TradeMemory: updated record {record_id} success={trade_success}")

    def update_by_record_id(self, record_id: str, trade_success: bool, execution_error: str = "") -> bool:
        """按 record_id 更新记录（替代 _last_record 语义，支持多源并发）

        从文件加载记录，找到指定 record_id，更新后追加修正版。
        返回是否找到并更新。
        """
        if not record_id:
            return False

        with self._lock:
            records_by_id: dict[str, dict] = {}
            try:
                with open(self.memory_file, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        data = json.loads(line)
                        rid = data.get("record_id", "")
                        records_by_id[rid] = data
            except OSError:
                return False

            target = records_by_id.get(record_id)
            if target is None:
                logger.debug(f"TradeMemory: record_id {record_id} not found")
                return False

            # 更新字段
            target["trade_success"] = trade_success
            target["execution_error"] = execution_error
            self._append_record(ParseRecord(**target))
            logger.debug(f"TradeMemory: updated record {record_id} success={trade_success} (by id)")
            return True

    def _append_record(self, record: ParseRecord) -> None:
        """追加记录到 JSONL 文件（调用方需持有锁）"""
        try:
            with open(self.memory_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")
            # 自动截断：文件行数超过 max_records * 2 时触发 trim
            self._maybe_trim()
        except OSError as e:
            logger.warning(f"TradeMemory: failed to write record: {e}")

    def _count_lines(self) -> int:
        """统计文件行数（快速估算）"""
        if not self.memory_file.exists():
            return 0
        with open(self.memory_file, "r", encoding="utf-8") as f:
            return sum(1 for _ in f)

    def _maybe_trim(self) -> None:
        """如果文件行数超过 max_records * 2，触发截断"""
        threshold = self.max_records * 2
        if self._count_lines() > threshold:
            self.trim_file()

    def _load_records(self, limit: int = 100) -> list[ParseRecord]:
        """从文件加载最近的记录（不包含重复的更新版本）"""
        if not self.memory_file.exists():
            return []
        records_by_id: dict[str, dict] = {}
        try:
            with open(self.memory_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    data = json.loads(line)
                    rid = data.get("record_id", "")
                    records_by_id[rid] = data  # 同名 record_id 保留最新版
        except OSError:
            return []

        # 按时间排序，取最新的
        sorted_records = sorted(
            records_by_id.values(),
            key=lambda x: x.get("timestamp", ""),
            reverse=True,
        )[:limit]

        return [ParseRecord(**r) for r in sorted_records]

    def get_recent_failures(self, limit: int = 5) -> list[ParseRecord]:
        """获取最近失败的记录（trade_success=False 且 error 非空）"""
        records = self._load_records(200)
        return [r for r in records if not r.trade_success and r.execution_error][:limit]

    def get_success_patterns(self, limit: int = 5) -> list[ParseRecord]:
        """获取最近成功的记录"""
        records = self._load_records(200)
        return [r for r in records if r.trade_success][:limit]

    def get_stats(self) -> dict:
        """获取统计信息"""
        records = self._load_records(500)
        total = len(records)
        success = sum(1 for r in records if r.trade_success)
        failed = total - success
        return {
            "total_records": total,
            "success_count": success,
            "failed_count": failed,
            "success_rate": f"{success / total * 100:.0f}%" if total > 0 else "N/A",
        }

    def build_learning_context(self) -> str:
        """构建注入到 LLM prompt 的学习上下文"""
        failures = self.get_recent_failures(3)
        successes = self.get_success_patterns(3)
        stats = self.get_stats()

        if not failures and not successes:
            return ""

        parts = ["\n## 近期交易学习（系统自动记录）\n"]
        parts.append(f"统计：共 {stats['total_records']} 条记录，成功 {stats['success_count']} 条，失败 {stats['failed_count']} 条\n")

        if failures:
            parts.append("### 最近失败的消息（注意避免误判）：")
            for f in failures:
                # 仅注入未熔断的失败模式
                if not self.learning_cb.is_frozen(f.predicted_action, f.execution_error):
                    parts.append(f'- "{f.message[:50]}" 被识别为 "{f.predicted_action}"，但执行失败：{f.execution_error}')
            if len(parts) > 2:  # 有实际注入的内容
                parts.append("")

        if successes:
            parts.append("### 最近成功的消息（确认识别正确）：")
            for s in successes:
                parts.append(f'- "{s.message[:50]}" 被识别为 "{s.predicted_action}"，执行成功')
            parts.append("")

        parts.append("注意：以上记录供参考，最终仍需独立判断每条消息。")
        return "\n".join(parts)

    def record_learning_outcome(self, action: str, success: bool, error_reason: str = "") -> list[str]:
        """交易完成后调用，更新熔断器状态。返回告警消息（触发熔断时）"""
        if success:
            self.learning_cb.on_success(action)
            return []
        return self.learning_cb.on_failure(action, error_reason)

    def mark_last_trade_as_failed(self, reason: str = "用户反馈：方向错误") -> bool:
        """用户纠错：将最近一条有效交易记录标记为失败

        当用户发送"错了"/"取消"等纠正消息时调用，弥补"执行成功但方向错了"的盲区。
        返回是否找到并更新。
        """
        with self._lock:
            records_by_id: dict[str, dict] = {}
            try:
                with open(self.memory_file, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        data = json.loads(line)
                        rid = data.get("record_id", "")
                        records_by_id[rid] = data
            except OSError:
                return False

            # 找最近一条有效交易记录（非 none、非种子、trade_success 未明确标记）
            for rid, data in reversed(list(records_by_id.items())):
                if rid.startswith("seed_"):
                    continue
                action = data.get("predicted_action", "none")
                if action != "none":
                    data["trade_success"] = False
                    data["execution_error"] = reason
                    record = ParseRecord(**data)
                    self._append_record(record)
                    logger.info(f"TradeMemory: user feedback marked {rid} as failed: {reason}")
                    return True

            return False

    def trim_file(self) -> None:
        with self._lock:
            if not self.memory_file.exists():
                return
            records = self._load_records(self.max_records * 3)
            if len(records) <= self.max_records:
                return
            # 种子记录永久保留，不删除
            seed_records = [r for r in records if r.record_id.startswith("seed_")]
            normal_records = [r for r in records if not r.record_id.startswith("seed_")]
            to_keep = seed_records + normal_records[:self.max_records]
            try:
                with open(self.memory_file, "w", encoding="utf-8") as f:
                    for r in reversed(to_keep):  # 按时间正序写入
                        f.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")
                # trim 后重置 _last_record，避免 update 指向不存在的记录
                self._last_record = None
                logger.debug(f"TradeMemory: trimmed to {len(to_keep)} records ({len(seed_records)} seeds + {len(normal_records[:self.max_records])} normal)")
            except OSError as e:
                logger.warning(f"TradeMemory: failed to trim file: {e}")
