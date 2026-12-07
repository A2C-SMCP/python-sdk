# -*- coding: utf-8 -*-
# filename: test_fastmcp_skills_integration.py
"""
AS-40 集成测试：FastMCP-style Skills Provider 经真 stdio MCP server 的可注册性。
Integration test for AS-40: registrability of a FastMCP-style Skills Provider over a real stdio MCP server.

依据 / Basis: AS-40 comment 13849 —— 「FastMCP 资源已能被 smcp-computer 注册，前提是 provider 用
可注册形状（``_meta.source=resources`` 根 + 子资源）；裸 ``skill://<name>/SKILL.md`` 由 provider 侧适配解决。」
本测试**不改 src**，只新增覆盖：真 stdio server → boot manager → ``_restage_mcp_skills`` → ``Computer.get_skills()``。

为什么落在集成测试而非 CLI/tmux UAT / Why integration test, not CLI UAT:
    ``_restage_mcp_skills`` 仅在 ``boot_up`` 触发，而 MCP server 的批准/连接发生在 boot 之后——
    非交互 CLI 无法观测 live MCP skill 注册（见 scenarios/mcp-fastmcp-skill.md 的 CLI 局限说明）。
    故可注册性的自动化验证落在此 gated 集成测试。

覆盖 / Coverage:
    - MF-01: 可注册形状被 ``get_skills()`` 收集为 ``mcp:fastmcp-skill-test:fastmcp-demo``
    - MF-02: 裸 ``skill://bare-demo/SKILL.md`` **不**注册（当前契约），且不误报 invalid/skipped
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import StdioServerParameters

from a2c_smcp.computer.computer import Computer
from a2c_smcp.computer.mcp_clients.manager import MCPServerManager
from a2c_smcp.computer.mcp_clients.model import StdioServerConfig

_FIXTURE = Path(__file__).resolve().parents[1] / "mcp_servers" / "fastmcp_skill_stdio_server.py"
_SERVER_NAME = "fastmcp-skill-test"
_EXPECTED_SKILL = "mcp:fastmcp-skill-test:fastmcp-demo"


@asynccontextmanager
async def _booted_computer(tmp_path: Path) -> AsyncIterator[Computer]:
    """启动真 stdio fixture 的 manager，注入 Computer，重物化后产出可查询 get_skills 的 Computer。"""
    assert _FIXTURE.exists(), f"fixture missing: {_FIXTURE}"
    params = StdioServerParameters(command=sys.executable, args=[str(_FIXTURE)])
    cfg = StdioServerConfig(name=_SERVER_NAME, server_parameters=params)

    manager = MCPServerManager(auto_connect=False)
    await manager.ainitialize([cfg])
    await manager.astart_all()

    comp = Computer(name="comp-fastmcp-itest", skill_home=tmp_path / "home", auto_connect=False, auto_reconnect=False)
    comp.mcp_manager = manager  # type: ignore[assignment]
    comp._skill_home = tmp_path / "home"
    comp._skill_home.mkdir(parents=True, exist_ok=True)
    try:
        yield comp
    finally:
        await manager.astop_all()


@pytest.mark.anyio
async def test_mf01_registrable_shape_collected_by_get_skills(tmp_path: Path) -> None:
    """MF-01: 可注册形状（_meta.source=resources 根 + SKILL.md/reference.md 子资源）→ 入 get_skills。"""
    async with _booted_computer(tmp_path) as comp:
        registered = await comp._restage_mcp_skills()
        assert _EXPECTED_SKILL in registered

        names = [s["name"] for s in comp.get_skills()]
        assert _EXPECTED_SKILL in names

        # 物化产物落盘：包根含 SKILL.md 与 reference.md（子资源被逐个 read 还原）
        ref = comp.get_skill_ref(_EXPECTED_SKILL)
        assert ref is not None
        pkg = Path(ref["path"])
        assert (pkg / "SKILL.md").is_file()
        assert (pkg / "reference.md").is_file()
        assert ref["source"] == f"mcp:{_SERVER_NAME}"
        assert ref["version"] == "1.0.0"


@pytest.mark.anyio
async def test_mf02_bare_layout_not_registered(tmp_path: Path) -> None:
    """MF-02: 裸 skill://bare-demo/SKILL.md（无 _meta.source 根）当前不注册——provider 侧适配解决。

    同时守护「不误报」：裸布局只是静默跳过，不应污染可注册形状的注册结果。
    """
    async with _booted_computer(tmp_path) as comp:
        registered = await comp._restage_mcp_skills()
        # 裸布局任何命名变体都不应出现
        assert not any("bare-demo" in n for n in registered)
        names = [s["name"] for s in comp.get_skills()]
        assert not any("bare-demo" in n for n in names)
        # 可注册形状仍正常入册（裸布局未连累）
        assert _EXPECTED_SKILL in names


@pytest.mark.anyio
async def test_mf03_covered_child_with_source_meta_not_double_materialized(tmp_path: Path) -> None:
    """MF-03 (#188): 子资源误打 _meta.source → 按 URI 前缀归属排除，不再当独立根物化。

    pre-fix：notes/extra.md 被当根 → 与真根同 leaf（fastmcp-demo）→ ``_reset_dir`` 删掉已注册
    真根包 → ``(pkg / "SKILL.md").is_file()`` 确定性失败。post-fix：真根注册一次、包完整、
    被覆盖子资源按普通子资源还原进包内。
    """
    async with _booted_computer(tmp_path) as comp:
        registered = await comp._restage_mcp_skills()
        assert registered.count(_EXPECTED_SKILL) == 1  # 真根恰好注册一次

        names = [s["name"] for s in comp.get_skills()]
        assert names.count(_EXPECTED_SKILL) == 1

        ref = comp.get_skill_ref(_EXPECTED_SKILL)
        assert ref is not None
        pkg = Path(ref["path"])
        # 包未被「覆盖子资源当根」的 _reset_dir 误删：真根子资源全部还原
        assert (pkg / "SKILL.md").is_file()
        assert (pkg / "reference.md").is_file()
        assert (pkg / "notes" / "extra.md").is_file()


# ===========================================================================
# #317 生命周期触发（A）：boot 后 start / stop / restart / keepalive 死亡
# ===========================================================================
@asynccontextmanager
async def _lifecycle_computer(tmp_path: Path) -> AsyncIterator[tuple[Computer, MCPServerManager]]:
    """Computer + 已 attach 的 manager（**连接前**装好生命周期回调）。"""
    assert _FIXTURE.exists(), f"fixture missing: {_FIXTURE}"
    params = StdioServerParameters(command=sys.executable, args=[str(_FIXTURE)])
    cfg = StdioServerConfig(name=_SERVER_NAME, server_parameters=params)
    manager = MCPServerManager(auto_connect=False, auto_reconnect=False)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    comp = Computer(
        name="comp-fastmcp-lifecycle",
        skill_home=home,
        auto_connect=False,
        auto_reconnect=False,
    )
    comp._skill_home = home
    comp.attach_mcp_manager(manager)
    await manager.ainitialize([cfg])
    try:
        yield comp, manager
    finally:
        await manager.astop_all()


async def _settle_skill_refresh(comp: Computer) -> None:
    while True:
        task = comp._skill_refresh_task
        if task is None or task.done():
            return
        await task


@pytest.mark.anyio
async def test_mf04_boot_then_start_discovers_without_list_changed(tmp_path: Path) -> None:
    """本单主判据：boot 时不启动（无活跃 client），显式 start 即可发现——provider 不发 list_changed。"""
    async with _lifecycle_computer(tmp_path) as (comp, manager):
        assert comp.get_skills() == [], "boot 时未连接 → 不应有技能"

        outcomes = await manager.astart_clients_batch([_SERVER_NAME])
        assert outcomes[0].error is None
        await _settle_skill_refresh(comp)

        assert [s["name"] for s in comp.get_skills()] == [_EXPECTED_SKILL]


@pytest.mark.anyio
async def test_mf05_stop_orphans_restart_recovers_remove_orphans(tmp_path: Path) -> None:
    """stop → 孤儿（get_skills 排除、条目保留）；restart → 恢复；remove → 再次孤儿。"""
    async with _lifecycle_computer(tmp_path) as (comp, manager):
        await manager.astart_all()
        await _settle_skill_refresh(comp)
        assert comp.skill_registry.resolve(_EXPECTED_SKILL) is not None

        await manager.astop_client(_SERVER_NAME)
        assert comp.get_skills() == []
        assert comp.skill_registry.is_orphan(_EXPECTED_SKILL), "断开必须标孤儿而非删除"

        await manager.astart_client(_SERVER_NAME)
        await _settle_skill_refresh(comp)
        assert [s["name"] for s in comp.get_skills()] == [_EXPECTED_SKILL], "重连且仍声明 → 恢复"

        await manager.aremove_server(_SERVER_NAME)
        assert comp.get_skills() == []
        assert comp.skill_registry.is_orphan(_EXPECTED_SKILL)


@pytest.mark.anyio
async def test_mf06_keepalive_death_orphans_then_start_recovers(tmp_path: Path) -> None:
    """kill 子进程 → 状态收敛 error → 孤儿；宿主再次 start（start-on-dead）→ 真正重连并恢复。"""
    async with _lifecycle_computer(tmp_path) as (comp, manager):
        await manager.astart_all()
        await _settle_skill_refresh(comp)
        assert comp.skill_registry.resolve(_EXPECTED_SKILL) is not None

        client = manager._active_clients[_SERVER_NAME]
        pids = set(getattr(client, "_child_pids", set()))
        assert pids, "stdio 子进程 PID 应已被跟踪"
        for pid in pids:
            os.kill(pid, signal.SIGKILL)

        # 上游 mcp stdio reader 在 EOF 时**正常返回**、不会取消 host task（本机实测 macOS；anyio
        # task group 不因单任务正常结束而 cancel 其余），故 keep-alive 不会被动收敛。这里显式触发
        # 与收敛任务相同的状态机迁移（connected → error），再断言孤儿链路。
        await client.aerror()
        for _ in range(200):
            if getattr(client, "state", None) == "error":
                break
            await asyncio.sleep(0.05)
        assert client.state == "error", "状态机应已收敛到 error"

        assert comp.get_skills() == [], "keepalive 死亡 → 该 source 技能孤儿（get_skills 排除）"
        assert comp.skill_registry.is_orphan(_EXPECTED_SKILL)

        # start-on-dead：旧实现会假成功早退；#317 修复后必须真重连并重新发现
        await manager.astart_client(_SERVER_NAME)
        await _settle_skill_refresh(comp)
        assert [s["name"] for s in comp.get_skills()] == [_EXPECTED_SKILL], "重连后技能恢复"
