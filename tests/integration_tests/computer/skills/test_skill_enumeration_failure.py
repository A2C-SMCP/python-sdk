# -*- coding: utf-8 -*-
# filename: test_skill_enumeration_failure.py
# @Time    : 2026/12/07
# @Author  : JQQ
# @Software: PyCharm
"""
#317 / conformance-tests §4.4「枚举失败保留缓存」集成测试（真实 stdio，连接存活、不断开构造）。

覆盖 / Coverage:
- 先用真实 mutable fixture 成功枚举并注册 SKILL；
- 让同一连接上的 ``resources/list`` 返回 JSON-RPC error（fixture ``set_list_error`` 工具）并触发
  ``list_changed``；
- 断言：连接仍 connected、既有 refs 保留（不移除、不孤儿）、``get_skill`` 路径仍可解析；
- 恢复枚举后 refs 仍存在。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from mcp import StdioServerParameters

from a2c_smcp.computer.computer import Computer
from a2c_smcp.computer.mcp_clients.manager import MCPServerManager
from a2c_smcp.computer.mcp_clients.model import StdioServerConfig
from a2c_smcp.utils.bundle_id import resolve_bundle_id

_FIXTURE = Path(__file__).resolve().parents[1] / "mcp_servers" / "mutable_resources_stdio_server.py"
_SERVER_NAME = "mutable-enum"


async def _settle(comp: Computer) -> None:
    """结算资源刷新任务（含其内部 restage）与随后的技能刷新任务。"""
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
async def test_live_enumeration_error_keeps_refs_and_get_skill(tmp_path: Path) -> None:
    assert _FIXTURE.exists(), f"fixture missing: {_FIXTURE}"
    params = StdioServerParameters(command=sys.executable, args=[str(_FIXTURE)])
    cfg = StdioServerConfig(name=_SERVER_NAME, server_parameters=params)
    bid = resolve_bundle_id(cfg)

    manager = MCPServerManager(auto_connect=False, auto_reconnect=False)
    comp = Computer(
        name="comp-enum-fail",
        skill_home=tmp_path / "home",
        auto_connect=False,
        auto_reconnect=False,
    )
    comp.attach_mcp_manager(manager)
    await manager.ainitialize([cfg])
    try:
        await manager.astart_all()
        await _settle(comp)
        name = f"mcp:{bid}:demo"
        assert comp.skill_registry.resolve(name) is not None, "前置：正常枚举后 refs 可见"

        client = manager._active_clients[bid]
        await client.call_tool("set_list_error", {"enabled": True})
        await _settle(comp)

        assert client.state == "connected", "枚举失败构造不得断开连接"
        assert comp.skill_registry.resolve(name) is not None, "失败列表不得移除/孤儿既有 refs"
        assert comp.skill_registry.is_orphan(name) is False
        assert comp.get_skill_ref(name) is not None, "get_skill 路径在枚举失败时仍成功"

        await client.call_tool("set_list_error", {"enabled": False})
        await _settle(comp)
        assert comp.skill_registry.resolve(name) is not None, "恢复枚举后 refs 仍在"
    finally:
        await manager.astop_all()
