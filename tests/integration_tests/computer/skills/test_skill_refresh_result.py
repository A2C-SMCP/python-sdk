# -*- coding: utf-8 -*-
# filename: test_skill_refresh_result.py
# @Time    : 2026/12/08
# @Author  : JQQ
# @Software: PyCharm
"""
#317 B 公共结构化刷新 API 的真实 stdio 集成测试。

覆盖 / Coverage:
- 多 server 完整成功（两夹具 URI 不同，避开 #323 同 URI 合并）；
- 单 source 枚举失败 → 部分成功（按 bundle 定位），失败 source 既有 refs 保留、get_skill 可读；
- 单 server 全失败 → ALL_SERVERS_FAILED；
- 恢复枚举 → 完整成功；
- stop → scoped refresh 不枚举、返回 INACTIVE/SUCCESS_EMPTY；restart → SUCCESS 并恢复技能。

夹具：``mutable_resources_stdio_server.py``（可注入 ``resources/list`` 错误）与
``fastmcp_skill_stdio_server.py``（资源模式 provider，不发 list_changed）。
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import StdioServerParameters

from a2c_smcp.computer.computer import Computer
from a2c_smcp.computer.mcp_clients.manager import MCPServerManager
from a2c_smcp.computer.mcp_clients.model import StdioServerConfig
from a2c_smcp.computer.skills.refresh import SkillRefreshStatus, SkillServerOutcomeKind

_HERE = Path(__file__).resolve().parents[1] / "mcp_servers"
_MUTABLE_FIXTURE = _HERE / "mutable_resources_stdio_server.py"
_FASTMCP_FIXTURE = _HERE / "fastmcp_skill_stdio_server.py"
_MUTABLE_NAME = "mutable-refresh"
_FASTMCP_NAME = "fastmcp-refresh"
_MUTABLE_SKILL = f"mcp:{_MUTABLE_NAME}:demo"
_FASTMCP_SKILL = f"mcp:{_FASTMCP_NAME}:fastmcp-demo"


def _cfg(path: Path, name: str) -> StdioServerConfig:
    assert path.exists(), f"fixture missing: {path}"
    return StdioServerConfig(
        name=name,
        server_parameters=StdioServerParameters(command=sys.executable, args=[str(path)]),
    )


@asynccontextmanager
async def _booted(tmp_path: Path, *, with_fastmcp: bool = True) -> AsyncIterator[tuple[Computer, MCPServerManager]]:
    """Computer + 已 attach 的 manager（连接前装好 lifecycle callback）。"""
    configs = [_cfg(_MUTABLE_FIXTURE, _MUTABLE_NAME)]
    if with_fastmcp:
        configs.append(_cfg(_FASTMCP_FIXTURE, _FASTMCP_NAME))
    manager = MCPServerManager(auto_connect=False, auto_reconnect=False)
    comp = Computer(
        name="comp-refresh-result-itest",
        skill_home=tmp_path / "home",
        auto_connect=False,
        auto_reconnect=False,
    )
    comp.attach_mcp_manager(manager)
    await manager.ainitialize(configs)
    try:
        yield comp, manager
    finally:
        await manager.astop_all()


async def _settle(comp: Computer) -> None:
    """结算资源刷新任务与随后的技能刷新任务（list_changed 会派发后台轮次）。"""
    while True:
        task = comp._resource_refresh_task
        if task is None or task.done():
            break
        await task
    while True:
        task = comp._skill_refresh_task
        if task is None or task.done():
            return
        await task


@pytest.mark.anyio
async def test_full_refresh_success_and_recovery_after_failure(tmp_path: Path) -> None:
    async with _booted(tmp_path) as (comp, manager):
        await manager.astart_all()
        await _settle(comp)
        assert comp.get_skill_ref(_MUTABLE_SKILL) is not None

        report = await comp.arefresh_mcp_skills()
        assert report.status is SkillRefreshStatus.SUCCESS
        rows = {row.bundle_id: row for row in report.servers}
        assert rows[_MUTABLE_NAME].outcome.kind is SkillServerOutcomeKind.SUCCESS
        assert rows[_FASTMCP_NAME].outcome.kind is SkillServerOutcomeKind.SUCCESS
        assert comp.get_skill_ref(_FASTMCP_SKILL) is not None

        # 同一连接上 resources/list 返回 JSON-RPC error（连接存活）→ 部分失败，既有 refs 保留。
        mutable_client = manager._active_clients[_MUTABLE_NAME]
        await mutable_client.call_tool("set_list_error", {"enabled": True})
        await _settle(comp)

        partial = await comp.arefresh_mcp_skills()
        assert partial.status is SkillRefreshStatus.PARTIAL_SUCCESS
        rows = {row.bundle_id: row for row in partial.servers}
        assert rows[_MUTABLE_NAME].outcome.kind is SkillServerOutcomeKind.FAILED
        assert rows[_FASTMCP_NAME].outcome.kind is SkillServerOutcomeKind.SUCCESS
        assert comp.get_skill_ref(_MUTABLE_SKILL) is not None, "枚举失败不得移除既有 ref"
        assert comp.skill_registry.is_orphan(_MUTABLE_SKILL) is False, "枚举失败不得标孤儿"

        await mutable_client.call_tool("set_list_error", {"enabled": False})
        await _settle(comp)
        recovered = await comp.arefresh_mcp_skills()
        assert recovered.status is SkillRefreshStatus.SUCCESS


@pytest.mark.anyio
async def test_single_server_all_failed_keeps_refs(tmp_path: Path) -> None:
    async with _booted(tmp_path, with_fastmcp=False) as (comp, manager):
        await manager.astart_all()
        await _settle(comp)
        assert comp.get_skill_ref(_MUTABLE_SKILL) is not None

        await manager._active_clients[_MUTABLE_NAME].call_tool("set_list_error", {"enabled": True})
        await _settle(comp)

        report = await comp.arefresh_mcp_skills()
        assert report.status is SkillRefreshStatus.ALL_SERVERS_FAILED
        assert report.servers[0].outcome.kind is SkillServerOutcomeKind.FAILED
        assert report.servers[0].outcome.message, "失败原因必须可按 bundle 定位"
        assert comp.get_skill_ref(_MUTABLE_SKILL) is not None
        assert comp.get_skills(), "失败列表不是移除/孤儿依据"


@pytest.mark.anyio
async def test_scoped_inactive_then_restart_recovers(tmp_path: Path) -> None:
    async with _booted(tmp_path, with_fastmcp=False) as (comp, manager):
        await manager.astart_all()
        await _settle(comp)
        assert comp.get_skill_ref(_MUTABLE_SKILL) is not None

        await manager.astop_client(_MUTABLE_NAME)
        assert comp.skill_registry.is_orphan(_MUTABLE_SKILL), "停止 → 确认断开 → 孤儿"

        stopped = await comp.arefresh_mcp_skills_for(_MUTABLE_NAME)
        assert stopped.status is SkillRefreshStatus.SUCCESS_EMPTY
        assert stopped.servers[0].outcome.kind is SkillServerOutcomeKind.INACTIVE

        await manager.astart_client(_MUTABLE_NAME)
        await _settle(comp)

        restarted = await comp.arefresh_mcp_skills_for(_MUTABLE_NAME)
        assert restarted.status is SkillRefreshStatus.SUCCESS
        assert comp.get_skill_ref(_MUTABLE_SKILL) is not None, "重连且仍声明 → 恢复"
