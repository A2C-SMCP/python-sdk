# -*- coding: utf-8 -*-
# filename: skill_enumeration.py
# @Time    : 2026/12/07
# @Author  : JQQ
# @Email   : jqq1716@gmail.com
# @Software: PyCharm
"""
MCP 源 ``skill://`` 枚举结果（#317 / mirror rust-sdk#308）。

为什么是独立 leaf 模块 / Why a standalone leaf module:
    manager 与 skills.staging 都需要这组类型，但 ``a2c_smcp.computer.skills`` 包 ``__init__`` 会拉入
    watcher（watchdog）等重依赖，manager 不应为此增负；本模块只依赖 ``mcp.types`` 与标准库。

语义 / Semantics:
    - ``OK``：完整枚举（含 0 条 = **权威空集**，是移除的权威依据）。
    - ``UNSUPPORTED_CAPABILITY``：Server 未声明 ``resources`` 能力——**不是**成功列表 → **保留**既有集合。
    - ``CLIENT_UNAVAILABLE``：client 未激活 / 会话不可用 → **保留**既有集合。
    - ``ENUMERATION_ERROR``：枚举异常 / 翻页上限 / 超时 → **保留**既有集合。
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from mcp.types import Resource

from a2c_smcp.utils.logger import get_logger

logger = get_logger(__name__)


class SkillEnumerationStatus(StrEnum):
    """单个来源的枚举状态 / Per-source enumeration status."""

    OK = "ok"
    UNSUPPORTED_CAPABILITY = "unsupported_capability"
    CLIENT_UNAVAILABLE = "client_unavailable"
    ENUMERATION_ERROR = "enumeration_error"


class ClientLifecycleEvent(StrEnum):
    """manager → Computer 的 client 生命周期事件（单一常量源，防两侧字面量漂移）。"""

    STARTED = "started"
    STOPPED = "stopped"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class SkillSourceEnumeration:
    """单个来源的枚举结论 / Enumeration outcome for one source."""

    status: SkillEnumerationStatus
    error: str | None = None


@dataclass(frozen=True)
class SkillResourceEnumeration:
    """一轮 MCP 源 SKILL 枚举的完整结果 / Full result of one mcp-source enumeration round.

    Attributes:
        pairs: ``(bundle_id, Resource)`` 列表（已按 ``skill://`` 过滤，完整消费 cursor）。
        sources: 每个被尝试来源的状态；**包括** 0 资源的 ``OK`` 来源。
        tokens: 每个在册来源枚举时的 ``(client 对象, active_client_generation)`` 快照（**含不可用 client**
            ——Computer 用它判断「同一 client 已死」并兜底标孤儿；guard 另以当前可用性为准）。
        detailed: ``False`` = 旧式 duck-typed manager 的回退结果（无 per-source 语义，走传统全量对账）。
    """

    pairs: list[tuple[str, Resource]]
    sources: dict[str, SkillSourceEnumeration]
    tokens: dict[str, tuple[Any, int]]
    detailed: bool = True

    @property
    def authoritative(self) -> set[str]:
        """本轮**成功完成的全量列表**的来源（移除的权威依据）/ Sources with a completed successful list.

        skill.md §5：只有成功完成的全量列表才是移除依据；``UNSUPPORTED_CAPABILITY`` 与
        ``ENUMERATION_ERROR`` 均不是成功列表，不得作为移除/孤儿依据。
        """
        return {
            bid for bid, source in self.sources.items() if source.status is SkillEnumerationStatus.OK
        }

    @classmethod
    async def from_manager(cls, manager: Any, bundle_id: str | None = None) -> SkillResourceEnumeration:
        """从 manager 获取枚举结果；旧式 manager 回退到 ``list_skill_resources``。

        Fallback keeps external duck-typed managers (and their legacy full-reconcile semantics) working:
        ``detailed=False`` tells the caller not to apply per-source authoritative rules.
        """
        # 能力探测用 callable + 返回值校验（而非裸 hasattr）：spec'd MagicMock 的方法虽存在但
        # 不可 await / 返回非预期类型，不得被当作 detailed manager（🟡10）。
        enumerate_fn = getattr(manager, "enumerate_skill_resources", None)
        if callable(enumerate_fn):
            candidate = enumerate_fn(bundle_id)
            if inspect.isawaitable(candidate):
                result = await candidate
                if isinstance(result, SkillResourceEnumeration):
                    return result
                logger.warning(
                    "enumerate_skill_resources returned %s, expected SkillResourceEnumeration; "
                    "falling back to list_skill_resources",
                    type(result).__name__,
                )
            else:
                logger.warning(
                    "enumerate_skill_resources is not awaitable on %s; falling back to list_skill_resources",
                    type(manager).__name__,
                )
        pairs = await manager.list_skill_resources(bundle_id)
        sources: dict[str, SkillSourceEnumeration] = {}
        for bid, _ in pairs:
            sources.setdefault(bid, SkillSourceEnumeration(SkillEnumerationStatus.OK))
        return cls(pairs=list(pairs), sources=sources, tokens={}, detailed=False)
