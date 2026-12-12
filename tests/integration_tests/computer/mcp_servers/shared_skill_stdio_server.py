# -*- coding: utf-8 -*-
# filename: shared_skill_stdio_server.py
"""
中文: 可运行期声明/撤销同一 ``skill://`` 根的 MCP Stdio 服务器，用于 #323 的「同 URI 多 server」集成测试。
英文: A stdio MCP server whose shared ``skill://`` root can be declared/undeclared at runtime, for the
      #323 shared-URI integration test.

为什么需要它 / Why this fixture exists:
    #323 的缺陷是 ``ResourceListChanged`` 的 skill 集合比较为**全局 URI 并集（source-blind）**：两个
    server 共享同一 ``skill://`` URI 时，单个 source 的移除/重新声明不改变并集 → 集合相等短路。
    本 fixture 让同一 URI 的声明状态在运行期可变（并即时广播 ``resources/list_changed``），
    测试可构造「A 移除（B 仍持有）→ A 重新声明」的真实 wire 序列。

资源形状 / Resource shape:
    **mounted 模式**单根 ``skill://shared/demo``（无子资源 URI）。刻意不用 resources 模式：
    旧实现的比较左侧是「全 skill:// URI 集（含子资源）」、右侧是「ref 根 URI 集」，含子资源的技能
    两侧恒不相等 → 旧代码永远不会短路，测试会假绿。mounted 单根让旧并集可与 active 投影相等，
    修复前用例才真红（短路 → A 的移除/重装不生效）。

启动 / Run: python shared_skill_stdio_server.py <mount_dir>
    ``<mount_dir>`` 含 ``SKILL.md``（frontmatter ``name: demo``，与 URI 叶子一致）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import mcp.types as types
from mcp.server.lowlevel.server import NotificationOptions, Server
from mcp.server.stdio import stdio_server

ROOT = "skill://shared/demo"

# 进程内状态（由工具调用驱动）/ in-process state driven by tool calls
_state: dict[str, object] = {"declared": True}

_SET_DECLARED = types.Tool(
    name="set_declared",
    description="Declare/undeclare the shared skill root and fire resources/list_changed",
    inputSchema={"type": "object", "properties": {"declared": {"type": "boolean"}}, "required": ["declared"]},
)

_TOUCH = types.Tool(
    name="touch",
    description="Fire resources/list_changed without changing the declared set",
    inputSchema={"type": "object", "properties": {}},
)


def build_resources(mount_dir: Path) -> list[types.Resource]:
    """按当前 ``declared`` 状态返回（0 或 1 个）mounted 根 / Current mounted root (0 or 1)."""
    if not _state["declared"]:
        return []
    return [
        types.Resource.model_validate(
            {
                "uri": ROOT,
                "name": "demo",
                "mimeType": "inode/directory",
                "_meta": {"source": "mounted", "mount_dir": str(mount_dir)},
            },
        ),
    ]


async def run() -> None:
    """中文: 启动服务器 / 英文: Start the server."""
    if len(sys.argv) < 2:
        raise SystemExit("usage: shared_skill_stdio_server.py <mount_dir>")
    mount_dir = Path(sys.argv[1]).resolve()

    server = Server(name="shared-skill-server", version="0.0.1", instructions="itest-shared-skill")

    @server.list_resources()
    async def _list_resources() -> list[types.Resource]:
        return build_resources(mount_dir)

    @server.read_resource()
    async def _read_resource(uri: types.AnyUrl) -> str:
        # mounted 模式由 SDK 复制 mount_dir，不走 read_resource；保留防御性实现便于人工排查。
        key = str(uri)
        if key == f"{ROOT}/SKILL.md" and (mount_dir / "SKILL.md").is_file():
            return (mount_dir / "SKILL.md").read_text(encoding="utf-8")
        raise FileNotFoundError(f"resource not found: {key}")

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        return [_SET_DECLARED, _TOUCH]

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict | None) -> list[types.TextContent]:
        ctx = server.request_context
        args = arguments or {}
        if name == "set_declared":
            _state["declared"] = bool(args.get("declared", False))
            await ctx.session.send_resource_list_changed()
            return [types.TextContent(type="text", text=f"declared={_state['declared']}")]
        if name == "touch":
            # 集合无变化的纯失效提示：用于「无变化不得发 server:update_skills」的阴性断言。
            await ctx.session.send_resource_list_changed()
            return [types.TextContent(type="text", text="touched")]
        return [types.TextContent(type="text", text=f"unknown tool: {name}")]

    async with stdio_server() as (read_stream, write_stream):
        init_opts = server.create_initialization_options(
            notification_options=NotificationOptions(resources_changed=True),
        )
        await server.run(read_stream, write_stream, init_opts)


if __name__ == "__main__":
    anyio.run(run)
