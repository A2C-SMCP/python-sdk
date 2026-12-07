# -*- coding: utf-8 -*-
# filename: stdio_client.py
# @Time    : 2025/8/19 10:55
# @Author  : JQQ
# @Email   : jqq1716@gmail.com
# @Software: PyCharm
import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, cast

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.client.session import MessageHandlerFnT
from mcp.shared.message import SessionMessage

from a2c_smcp.computer.mcp_clients._proc import list_own_child_pids
from a2c_smcp.computer.mcp_clients.base_client import BaseMCPClient


class _EOFWatchReceiveStream:
    """包裹 MCP stdio 的 read stream：EndOfStream / ClosedResource 时通知基类传输已死（#317）。

    为什么需要 / Why：mcp 的 ``stdio_client.stdout_reader`` 在子进程 EOF 时**正常返回**，anyio task
    group 不会因单任务正常结束而取消 host task，``ClientSession._receive_loop`` 也随之静默结束；
    基类 keep-alive 仍在等 ``close_event``，永远不会收敛到 ``error``（实测 SIGKILL 子进程后仍
    ``connected``/``is_session_usable=True``）。本 proxy 在 receive 层观察 EOF/关闭并调用
    ``BaseMCPClient._on_transport_eof``，驱动既有收敛路径（conformance §4.4「重连恢复孤儿」）。

    只实现 ``ClientSession`` 实际使用的流接口（``async with`` / ``async for`` / ``receive`` / ``aclose``）。
    """

    def __init__(self, inner: Any, on_eof: Callable[[], None]) -> None:
        self._inner = inner
        self._on_eof = on_eof

    def __aiter__(self) -> "_EOFWatchReceiveStream":
        return self

    async def __anext__(self) -> Any:
        try:
            return await self._inner.receive()
        except (anyio.EndOfStream, anyio.ClosedResourceError):
            self._on_eof()
            raise StopAsyncIteration from None

    async def receive(self) -> Any:
        try:
            return await self._inner.receive()
        except (anyio.EndOfStream, anyio.ClosedResourceError):
            self._on_eof()
            raise

    async def __aenter__(self) -> "_EOFWatchReceiveStream":
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._inner.__aexit__(*exc)

    async def aclose(self) -> None:
        await self._inner.aclose()


# 进程启动串行锁：在「快照前→进入 stdio_client（spawn）→快照后」期间串行化，确保并发启动多个
# stdio client 时，新出现的子进程被准确归属到本 client（用于「兑底强杀」的 PID 捕获）。
# Spawn lock: serialize the snapshot→spawn→snapshot window so concurrent stdio startups can't
# mis-attribute children across clients when capturing PIDs for the force-kill fallback.
_SPAWN_LOCK = asyncio.Lock()


class StdioMCPClient(BaseMCPClient[StdioServerParameters]):
    def __init__(
        self,
        params: StdioServerParameters,
        state_change_callback: Callable[[str, str], None | Awaitable[None]] | None = None,
        message_handler: MessageHandlerFnT | None = None,
    ) -> None:
        """
        初始化STDIO客户端，支持传入自定义 message_handler
        Initialize STDIO client with optional message_handler
        """
        assert isinstance(params, StdioServerParameters), "params must be an instance of StdioServerParameters"
        super().__init__(params, state_change_callback, message_handler)

    async def _create_async_session(self) -> ClientSession:
        """
        创建异步会话

        Returns:
            ClientSession: 异步会话
        """
        # 在串行窗口内「快照→spawn→快照」捕获本 client 启动的子进程 PID，供基类「兑底强杀」使用。
        # mcp 的 stdio_client 在 enter 期间 spawn 子进程；差集即本 client 的子进程。
        # Capture child PIDs spawned by this client (snapshot→spawn→snapshot under the lock) for the
        # base-class force-kill fallback. mcp's stdio_client spawns the child during context entry.
        async with _SPAWN_LOCK:
            _children_before = list_own_child_pids()
            stdout, stdin = await self._aexit_stack.enter_async_context(stdio_client(self.params))
            self._child_pids = list_own_child_pids() - _children_before
        # #317：包装 read stream，在子进程 EOF/流关闭时把「传输已死」信号交给基类收敛到 error。
        # Wrap the read stream so child EOF / stream close drives the base-class error convergence.
        read_stream = cast(
            "MemoryObjectReceiveStream[SessionMessage | Exception]",
            _EOFWatchReceiveStream(stdout, self._on_transport_eof),
        )
        # 如果提供了 message_handler，则一并传入 ClientSession
        # If message_handler is provided, pass it into ClientSession
        client_session = await self._aexit_stack.enter_async_context(
            ClientSession(read_stream, stdin, message_handler=self._message_handler),
        )
        return client_session
