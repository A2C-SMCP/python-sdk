# -*- coding: utf-8 -*-
# filename: refresh.py
# @Time    : 2026/12/08
# @Author  : JQQ
# @Email   : jqq1716@gmail.com
# @Software: PyCharm
"""
#317 B：公共结构化 MCP SKILL 刷新结果 / Public structured MCP SKILL refresh result.

SDK-local API（非协议 wire）：协议依据 ``skill.md §5``（安装生命周期）+ Issue #317 B 范围裁决。
镜像 rust-sdk PR #311 的 ``McpSkillRefreshReport`` 语义；API 形状各 SDK 自治。

状态口径 / Status semantics:
    - ``SUCCESS`` / ``SUCCESS_EMPTY``：所有被尝试的 source 都给出权威结论（成功列表，或未声明
      ``resources`` capability——「该通道无技能」不是刷新失败），且作用域内活跃集合非空 / 为空。
    - ``PARTIAL_SUCCESS``：≥1 个权威结论 + 失败 / 代际过期 / 单技能物化失败。
    - ``ALL_SERVERS_FAILED``：所有被尝试的 source 均失败（枚举失败或会话不可用；既有 refs 按协议保留）。
      已尝试但会话不可用（``CLIENT_UNAVAILABLE``）按 **failed** 计（对齐 rust-sdk #311）；``INACTIVE`` 行
      只用于「未尝试的已知来源」与 scoped 确认不可用的早退分支。
    - ``UNAVAILABLE``：停机 / manager / SKILL Home 未就绪 / 非法 bundle_id。
    - ``SUPERSEDED``：结果因代际过期被丢弃，或「无成功明细但 registry 仍有活跃 ref」的不完整结果。

与 rust 的差异：Python A（#317）按协议 @be080ac 对**能力缺失**保留既有 refs（rust #311 注释仍写
「权威空集」并会移除）；B 不改变该行为，仅在状态口径上与 rust 一致（能力缺失计入 completed）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from a2c_smcp.computer.mcp_clients.skill_enumeration import SkillEnumerationStatus
from a2c_smcp.utils.git_url import redact_git_urls_in_text, sanitize_text_for_diagnostics
from a2c_smcp.utils.logger import truncate

__all__ = [
    "SkillMaterializationFailure",
    "SkillRefreshResult",
    "SkillRefreshScope",
    "SkillRefreshStatus",
    "SkillServerOutcome",
    "SkillServerOutcomeKind",
    "SkillServerRefresh",
]

# 面向宿主的错误文案上限：足够定位，不把整段上游 JSON / traceback 带进结果。
_REFRESH_MESSAGE_LIMIT = 300


class SkillRefreshScope(StrEnum):
    """刷新作用域 / Refresh scope."""

    ALL = "all"
    BUNDLE = "bundle"


class SkillRefreshStatus(StrEnum):
    """一轮刷新的整体状态 / Overall refresh status."""

    SUCCESS = "success"
    SUCCESS_EMPTY = "success_empty"
    PARTIAL_SUCCESS = "partial_success"
    ALL_SERVERS_FAILED = "all_servers_failed"
    UNAVAILABLE = "unavailable"
    SUPERSEDED = "superseded"


class SkillServerOutcomeKind(StrEnum):
    """单 source 的刷新结论 / Per-source refresh outcome kind."""

    SUCCESS = "success"
    NO_RESOURCES_CAPABILITY = "no_resources_capability"
    INACTIVE = "inactive"
    FAILED = "failed"
    SUPERSEDED = "superseded"


@dataclass(frozen=True, slots=True)
class SkillServerOutcome:
    """单 source 结论;``resources`` 仅对 ``SUCCESS`` 有意义（枚举到的 ``skill://`` 条数，含子资源）。"""

    kind: SkillServerOutcomeKind
    resources: int = 0
    message: str | None = None


@dataclass(frozen=True, slots=True)
class SkillMaterializationFailure:
    """单 SKILL 物化失败（该 URI 的既有版本按协议保留）/ One materialization failure, old version retained."""

    bundle_id: str
    uri: str
    message: str


@dataclass(frozen=True, slots=True)
class SkillServerRefresh:
    """单 source 刷新明细 / Per-source refresh detail."""

    bundle_id: str
    outcome: SkillServerOutcome
    skills_registered: tuple[str, ...] = ()
    skills_removed: tuple[str, ...] = ()
    skills_orphaned: tuple[str, ...] = ()
    materialization_failures: tuple[SkillMaterializationFailure, ...] = ()


@dataclass(frozen=True, slots=True)
class SkillRefreshResult:
    """一轮 MCP 源 SKILL 刷新的结构化结果 / Structured result of one MCP-source SKILL refresh."""

    scope: SkillRefreshScope
    status: SkillRefreshStatus
    bundle_id: str | None = None
    servers: tuple[SkillServerRefresh, ...] = ()
    skills_registered: tuple[str, ...] = ()
    skills_removed: tuple[str, ...] = ()
    skills_orphaned: tuple[str, ...] = ()
    registry_changed: bool = False
    # UNAVAILABLE / 整轮异常时的已脱敏短文本；正常轮为 None。
    error: str | None = None


def truncate_refresh_message(text: str, *, limit: int = _REFRESH_MESSAGE_LIMIT) -> str:
    """已脱敏文案的宿主上限截断（与 :func:`sanitize_refresh_message` 共用同一 limit）。"""
    return truncate(text, max_len=limit)


def sanitize_refresh_message(text: str, *, limit: int = _REFRESH_MESSAGE_LIMIT) -> str:
    """宿主可见错误文案的单一脱敏出口（先脱敏后截断；截断不得先于脱敏）。"""
    return truncate_refresh_message(sanitize_text_for_diagnostics(redact_git_urls_in_text(text)), limit=limit)


def server_outcome_from_enumeration(
    status: SkillEnumerationStatus,
    *,
    resources: int = 0,
    error: str | None = None,
) -> SkillServerOutcome:
    """枚举结论 → 报告行结论（见模块 docstring 的状态口径）。

    ``CLIENT_UNAVAILABLE`` = **已尝试但会话不可用**：按 rust-sdk #311 视为失败（不是
    ``INACTIVE``——否则会和「未尝试的已知来源」混淆，并让整体误报成功）。``INACTIVE`` 行只由
    scoped 确认不可用早退与全量未尝试的 known source 构造。
    """
    if status is SkillEnumerationStatus.OK:
        return SkillServerOutcome(SkillServerOutcomeKind.SUCCESS, resources=resources)
    if status is SkillEnumerationStatus.UNSUPPORTED_CAPABILITY:
        return SkillServerOutcome(
            SkillServerOutcomeKind.NO_RESOURCES_CAPABILITY,
            message=sanitize_refresh_message(error) if error else None,
        )
    return SkillServerOutcome(
        SkillServerOutcomeKind.FAILED,
        message=sanitize_refresh_message(error) if error else None,
    )


def derive_status(
    *,
    servers: Sequence[SkillServerRefresh],
    active_skill_count: int,
    detailed: bool = True,
) -> SkillRefreshStatus:
    """由最终 per-server 结论多重集推导整体状态（纯函数，与 rust #311 同序）。

    ``detailed=False``（旧式 duck-typed manager 降级路径）没有 per-server 明细，无法区分失败；
    只按活跃集合报 SUCCESS / SUCCESS_EMPTY，绝不误报 SUPERSEDED。
    """
    if not detailed:
        return SkillRefreshStatus.SUCCESS if active_skill_count > 0 else SkillRefreshStatus.SUCCESS_EMPTY

    kinds = [server.outcome.kind for server in servers]
    completed = sum(
        1
        for kind in kinds
        if kind in (SkillServerOutcomeKind.SUCCESS, SkillServerOutcomeKind.NO_RESOURCES_CAPABILITY)
    )
    failed = sum(1 for kind in kinds if kind is SkillServerOutcomeKind.FAILED)
    superseded = sum(1 for kind in kinds if kind is SkillServerOutcomeKind.SUPERSEDED)
    materialization_failed = any(server.materialization_failures for server in servers)

    if completed == 0 and failed == 0 and superseded == 0:
        # 无任何 per-server 明细但 registry 仍有活跃 ref：结果不完整，不可报 SuccessEmpty。
        return SkillRefreshStatus.SUCCESS_EMPTY if active_skill_count == 0 else SkillRefreshStatus.SUPERSEDED
    if completed == 0 and superseded > 0:
        return SkillRefreshStatus.SUPERSEDED
    if completed == 0 and failed > 0:
        return SkillRefreshStatus.ALL_SERVERS_FAILED
    if failed > 0 or superseded > 0 or materialization_failed:
        return SkillRefreshStatus.PARTIAL_SUCCESS
    if active_skill_count == 0:
        return SkillRefreshStatus.SUCCESS_EMPTY
    return SkillRefreshStatus.SUCCESS


def unavailable_result(
    scope: SkillRefreshScope,
    *,
    bundle_id: str | None = None,
    error: str | None = None,
) -> SkillRefreshResult:
    """UNAVAILABLE 结果的单一构造（停机 / manager/home 未就绪 / 非法 bundle_id）。

    ``error`` 是宿主可见文案：统一走 :func:`sanitize_refresh_message`（脱敏 + 截断），
    调用方不得把原始 ``repr`` / 凭据 URL 直接塞进结果。
    """
    return SkillRefreshResult(
        scope=scope,
        bundle_id=bundle_id,
        status=SkillRefreshStatus.UNAVAILABLE,
        error=sanitize_refresh_message(error) if error is not None else None,
    )


def build_report(
    *,
    scope: SkillRefreshScope,
    bundle_id: str | None,
    servers: Sequence[SkillServerRefresh],
    active_skill_count: int,
    registry_changed: bool,
    detailed: bool = True,
    error: str | None = None,
    skills_registered: Sequence[str] | None = None,
    skills_removed: Sequence[str] | None = None,
    skills_orphaned: Sequence[str] | None = None,
) -> SkillRefreshResult:
    """组装报告：排序 + 全局并集 + 状态推导（异常降级路径可用显式全局列表覆盖并集）。"""
    ordered_servers = tuple(sorted(servers, key=lambda server: server.bundle_id))
    registered = (
        tuple(sorted(skills_registered))
        if skills_registered is not None
        else tuple(sorted({name for server in ordered_servers for name in server.skills_registered}))
    )
    removed = (
        tuple(sorted(skills_removed))
        if skills_removed is not None
        else tuple(sorted({name for server in ordered_servers for name in server.skills_removed}))
    )
    orphaned = (
        tuple(sorted(skills_orphaned))
        if skills_orphaned is not None
        else tuple(sorted({name for server in ordered_servers for name in server.skills_orphaned}))
    )
    return SkillRefreshResult(
        scope=scope,
        bundle_id=bundle_id,
        status=derive_status(
            servers=ordered_servers,
            active_skill_count=active_skill_count,
            detailed=detailed,
        ),
        servers=ordered_servers,
        skills_registered=registered,
        skills_removed=removed,
        skills_orphaned=orphaned,
        registry_changed=registry_changed,
        error=error,
    )
