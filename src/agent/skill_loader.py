"""Skill 系统 — 交易策略 Skill 化，动态加载

参考 Hermes Agent 的 Skills 系统，将不同的交易策略封装为独立的 Skill 文件。
Agent 在解析消息前自动匹配相关的 Skill，并注入到 LLM prompt 中。

每个 Skill 是一个 Markdown 文件，包含 frontmatter（name, triggers）和策略规则正文。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger


@dataclass
class Skill:
    """单个 Skill"""
    name: str
    triggers: list[str]
    content: str  # Markdown 正文（不含 frontmatter）


def _parse_frontmatter(text: str) -> tuple[str, list[str], str]:
    """解析 Skill 文件的 frontmatter

    格式：
    ---
    name: trend_following
    triggers: ["趋势", "顺势", "追"]
    ---
    正文内容...
    """
    m = re.match(r'^---\s*\n(.*?)\n---\s*\n(.*)', text, re.DOTALL)
    if not m:
        return "unnamed", [], text

    meta_text = m.group(1)
    content = m.group(2).strip()

    name = "unnamed"
    triggers: list[str] = []

    # 提取 name
    name_m = re.search(r'^name:\s*(.+)$', meta_text, re.MULTILINE)
    if name_m:
        name = name_m.group(1).strip()

    # 提取 triggers（支持 JSON 数组格式）
    triggers_m = re.search(r'triggers:\s*\[(.+?)\]', meta_text, re.DOTALL)
    if triggers_m:
        items = triggers_m.group(1)
        triggers = [s.strip().strip('"\'') for s in items.split(",") if s.strip()]

    return name, triggers, content


class SkillRegistry:
    """Skill 注册表 — 从目录加载 Skill，按关键词匹配"""

    def __init__(self, skills_dir: str):
        self.skills: list[Skill] = []
        self._load_skills(skills_dir)

    def _load_skills(self, skills_dir: str) -> None:
        """从目录加载所有 .md Skill 文件"""
        dir_path = Path(skills_dir)
        if not dir_path.exists():
            logger.warning(f"Skills directory not found: {skills_dir}")
            return

        for md_file in sorted(dir_path.glob("*.md")):
            try:
                text = md_file.read_text(encoding="utf-8")
                name, triggers, content = _parse_frontmatter(text)
                if content:
                    self.skills.append(Skill(name=name, triggers=triggers, content=content))
                    logger.debug(f"Loaded skill: {name} ({len(triggers)} triggers)")
            except Exception as e:
                logger.warning(f"Failed to load skill from {md_file}: {e}")

        logger.info(f"Loaded {len(self.skills)} skills from {skills_dir}")

    def match_skills(self, message: str) -> list[Skill]:
        """基于关键词匹配相关的 Skill"""
        matched = []
        for skill in self.skills:
            if any(trigger.lower() in message.lower() for trigger in skill.triggers):
                matched.append(skill)
        # 按触发词数量排序（越多越相关）
        matched.sort(
            key=lambda s: sum(1 for t in s.triggers if t.lower() in message.lower()),
            reverse=True,
        )
        return matched

    def build_skills_context(self, matched: list[Skill]) -> str:
        """构建注入到 LLM prompt 的 Skill 上下文"""
        if not matched:
            return ""

        parts = ["## 相关交易策略（系统自动匹配）\n"]
        for skill in matched:
            parts.append(f"### {skill.name}\n{skill.content}\n")
        return "\n".join(parts)
