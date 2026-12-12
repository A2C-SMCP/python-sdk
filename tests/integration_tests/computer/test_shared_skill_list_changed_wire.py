# -*- coding: utf-8 -*-
# filename: test_shared_skill_list_changed_wire.py
"""
集成测试（#323）：同 URI 多 server 的 ``ResourceListChanged`` **真实 wire** 回归锁。

Integration test for #323: real-wire regression lock for the source-blind union short-circuit.

背景 / Background：
    旧实现 ``_on_resource_list_changed_skills`` 用**全局** ``skill://`` URI 集合比较（source-blind）。
    两个 MCP server 共享同一 ``skill://shared/demo`` 时：A 的成功全量列表移除该 URI（B 仍持有）→
    并集不变 → 不重刷 → ``mcp:<a>:demo`` 陈旧残留；A 重新声明 → 仍不变 → 不重装 → 静默缺项。
    协议 skill.md §5：成功完成的全量列表是该 source 的技能**移除**权威；list_changed 只是失效提示。

判据 / Criterion（真实 stdio 链路，双 server 同 URI）：
    1. A 撤销声明 + list_changed → ``mcp:shared-a:demo`` 消失、``mcp:shared-b:demo`` 不受累；
    2. A 重新声明 + list_changed → ``mcp:shared-a:demo`` 重装且包落盘；
    3. 无变化 ``touch`` + list_changed → 不产生 ``server:update_skills``（wire 噪声门控）。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import StdioServerParameters

from a2c_smcp.computer.computer import Computer
from a2c_smcp.computer.mcp_clients.model import StdioServerConfig, ToolMeta

_FIXTURE = Path(__file__).parent / "mcp_servers" / "shared_skill_stdio_server.py"
_SERVER_A = "shared-a"
_SERVER_B = "shared-b"
_SKILL_A = f"mcp:{_SERVER_A}:demo"
_SKILL_B = f"mcp:{_SERVER_B}:demo"
_TOOL_TIMEOUT = 10.0

_SKILL_MD = (
    "---\n"
    "name: demo\n"
    "description: shared-uri wire fixture skill\n"
    "license: MIT\n"
    "---\n"
    "# Shared Demo\n\n中文: 同 URI 多 server 夹具。英文: shared-URI fixture.\n"
)


class _RecordingClient:
    """记录 Socket.IO emit 次数的伪客户端 / Fake Socket.IO client counting emits."""

    def __init__(self) -> None:
        self.skills_emits = 0

    async def emit_refresh_desktop(self) -> None:
        return None

    async def emit_update_skills(self) -> None:
        self.skills_emits += 1


def _config(server: str, mount_dir: Path) -> StdioServerConfig:
    """两个 server 用同一 fixture、同一 mount_dir（各自 bundle_id 独立）。"""
    return StdioServerConfig(
        name=server,
        server_parameters=StdioServerParameters(command=sys.executable, args=[str(_FIXTURE), str(mount_dir)]),
        default_tool_meta=ToolMeta(auto_apply=True),
    )


async def _drive_tool(computer: Computer, server: str, tool: str, args: dict[str, Any]) -> None:
    """调用一个会触发资源通知的工具，**要求它在有界时间内返回**（#210 同款判据）。"""
    assert computer.mcp_manager is not None
    await asyncio.wait_for(computer.mcp_manager.aexecute_tool(f"{server}__{tool}", args), timeout=_TOOL_TIMEOUT)


async def _drain_resource_refresh(computer: Computer, timeout: float = 10.0) -> None:
    """等待资源刷新后台任务结算（轮询任务句柄——通知异步到达后才创建任务）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        task = computer._resource_refresh_task
        if task is not None and not task.done():
            await task
            continue
        if task is not None:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("等待资源刷新任务结算超时")


async def _drain_skill_refresh(computer: Computer, timeout: float = 10.0) -> None:
    """等待生命周期/通知派生的技能刷新任务结算。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        task = computer._skill_refresh_task
        if task is not None and not task.done():
            await task
            continue
        return
    raise AssertionError("等待技能刷新任务结算超时")


@pytest.mark.anyio
async def test_shared_skill_wire_lifecycle_removal_reinstall_noop(tmp_path: Path) -> None:
    """同 URI 双 server：A 移除/重装/无变化三段——真实 wire 回归锁（修复前第一段红）。"""
    mount_dir = tmp_path / "mount"
    mount_dir.mkdir()
    (mount_dir / "SKILL.md").write_text(_SKILL_MD, encoding="utf-8")

    computer = Computer(
        name="comp-323",
        mcp_servers={_config(_SERVER_A, mount_dir), _config(_SERVER_B, mount_dir)},
        skill_home=tmp_path / "home",
    )
    await computer.boot_up()
    # boot 后才挂客户端：boot 期 lifecycle eager 不登记 force_notify（否则「无变化不发」被污染）。
    client = _RecordingClient()
    computer.socketio_client = client  # type: ignore[assignment]
    try:
        await _drain_skill_refresh(computer)
        assert computer._skill_force_notify == set(), "boot 后挂客户端不得遗留 eager force"

        ref_a = computer.get_skill_ref(_SKILL_A)
        ref_b = computer.get_skill_ref(_SKILL_B)
        assert ref_a is not None, "boot 期须同时注册共享 URI 的两个 source"
        assert ref_b is not None
        path_b = Path(ref_b["path"])
        assert (path_b / "SKILL.md").is_file()

        await computer._skill_debouncer.aflush()
        baseline = client.skills_emits

        # ── ① A 撤销声明（B 仍持有同一 URI）→ A 移除、B 不受累 ─────────────────
        await _drive_tool(computer, _SERVER_A, "set_declared", {"declared": False})
        await _drain_resource_refresh(computer)
        await _drain_skill_refresh(computer)
        await computer._skill_debouncer.aflush()

        assert computer.get_skill_ref(_SKILL_A) is None, "A 的成功空列表是移除权威——不得被全局并集短路"
        assert computer.get_skill_ref(_SKILL_B) is not None, "B 仍声明同一 URI，不得受 A 的移除牵连"
        assert (path_b / "SKILL.md").is_file(), "B 的包不得被 A 的刷新波及"
        assert client.skills_emits > baseline, "移除是真实变化，必须发 server:update_skills"
        baseline = client.skills_emits

        # ── ② A 重新声明（同 client、URI 并集仍不变）→ 重装 ────────────────────
        await _drive_tool(computer, _SERVER_A, "set_declared", {"declared": True})
        await _drain_resource_refresh(computer)
        await _drain_skill_refresh(computer)
        await computer._skill_debouncer.aflush()

        ref_a = computer.get_skill_ref(_SKILL_A)
        assert ref_a is not None, "A 重新声明 + list_changed 必须重装（并集比较会短路）"
        assert (Path(ref_a["path"]) / "SKILL.md").is_file(), "重装必须真实物化落盘"
        assert client.skills_emits > baseline, "重装是真实变化，必须发 server:update_skills"
        baseline = client.skills_emits

        # ── ③ 无变化 list_changed → 不得发 update_skills（wire 噪声门控）──────────
        await _drive_tool(computer, _SERVER_A, "touch", {})
        await _drain_resource_refresh(computer)
        await _drain_skill_refresh(computer)
        await computer._skill_debouncer.aflush()

        assert client.skills_emits == baseline, "集合/引用无真实变化的 list_changed 不得发 server:update_skills"
    finally:
        await computer.shutdown()
