# -*- coding: utf-8 -*-
"""
#316 自动重连必须使用认证提供者的**当前**凭据（真实 wire，sync + async）。

背景：``connect_to_server`` 此前在连接前一次性求值 ``get_connection_auth`` / ``get_connection_headers``
并把**静态 dict** 传给 socketio；python-socketio 自动重连复用 ``connection_auth``，token 过期后重连持续被
服务端拒绝 → namespace 未连上 → 工具调用抛 ``BadNamespaceError``。

本文件用一个**强校验当前有效 token** 的真实 Socket.IO 服务端复现：首连 A → 轮换到 B → 强制断链 →
重连必须以 B 建立新 SID、重放 Office、工具调用成功。修复前该用例在「等待新 SID」处红（无新 SID）。

Real-wire coverage for #316: the reconnect CONNECT must carry the provider's current token.

实现约束（架构师派单）：
- sync 断链用 ``ws.abort()``（``close()`` 与服务端读循环有竞态）；async 用 ``await ws.close()``。
- **不**断言 provider 调用次数 = 重连尝试次数（``auth`` 按建链求值、``headers`` 按 connect 尝试求值，
  合用一个计数器会误判）；主判据 = 重连后的 CONNECT 携带 B。
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncGenerator, Iterator
from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent
from socketio import ASGIApp, AsyncServer, Server, WSGIApp
from socketio.exceptions import ConnectionError as SioConnectionError
from werkzeug.serving import make_server

from a2c_smcp.agent.auth import DefaultAgentAuthProvider
from a2c_smcp.agent.client import AsyncSMCPAgentClient
from a2c_smcp.agent.sync_client import SMCPAgentClient
from a2c_smcp.server.auth import AuthenticationProvider
from a2c_smcp.server.sync_auth import SyncAuthenticationProvider
from a2c_smcp.smcp import SMCP_NAMESPACE
from a2c_smcp.testing import UvicornTestServer
from tests.integration_tests.mock_socketio_server import MockComputerServerNamespace
from tests.integration_tests.mock_sync_smcp_server import MockSyncSMCPNamespace

_CONNECT_TIMEOUT = 15.0
_WAIT_INTERVAL = 0.01
_OFFICE = "agent-auth-refresh-office"
_AGENT_NAME = "agent-auth-refresh-1"
_TOKEN_A = "token-A"
_TOKEN_B = "token-B"


# ── 服务端：强校验「当前有效 token」 ─────────────────────────────────────────────
class _RotatingTokenAuthProvider(AuthenticationProvider):
    """只接受 ``valid_token``；记录每次 CONNECT 尝试携带的 token（accepted / rejected）。"""

    def __init__(self, token: str = _TOKEN_A) -> None:
        self.valid_token = token
        self.accepted: list[str | None] = []
        self.rejected: list[str | None] = []

    async def authenticate(self, sio: Any, environ: dict, auth: dict | None, headers: list) -> bool:
        token = auth.get("token") if isinstance(auth, dict) else None
        if token == self.valid_token:
            self.accepted.append(token)
            return True
        self.rejected.append(token)
        return False


class _RotatingSyncTokenAuthProvider(SyncAuthenticationProvider):
    """sync 镜像：只接受 ``valid_token`` 并记录每次 CONNECT 的 token。"""

    def __init__(self, token: str = _TOKEN_A) -> None:
        self.valid_token = token
        self.accepted: list[str | None] = []
        self.rejected: list[str | None] = []

    def authenticate(self, sio: Any, environ: dict, auth: dict | None, headers: list) -> bool:
        token = auth.get("token") if isinstance(auth, dict) else None
        if token == self.valid_token:
            self.accepted.append(token)
            return True
        self.rejected.append(token)
        return False


class _AuthRecordingNamespace(MockComputerServerNamespace):
    """记录入房重放；认证走真实 ``AuthenticationProvider``（强校验当前 token）。"""

    def __init__(self, provider: _RotatingTokenAuthProvider) -> None:
        super().__init__()
        self.auth_provider = provider
        self.join_record: list[tuple[str, dict]] = []
        self.joined = asyncio.Event()
        self.connect_count = 0
        self.route_headers: list[str | None] = []

    async def on_connect(self, sid: str, environ: dict, auth: dict | None = None) -> bool:  # type: ignore[override]
        result = await super().on_connect(sid, environ, auth)
        self.connect_count += 1
        # 线上观测 provider headers 的实际值（不是 Agent 侧调用计数；WSGI 约定 HTTP_ 前缀 + 下划线）
        self.route_headers.append(environ.get("HTTP_X_ROUTE"))
        return result

    async def on_server_join_office(self, sid: str, data: Any):  # type: ignore[override]
        result = await super().on_server_join_office(sid, data)
        self.join_record.append((sid, dict(data)))
        self.joined.set()
        return result

    def on_client_tool_call(self, sid: str, data: Any = None, *_extra: Any) -> dict:
        """固定应答（async 替身无真实 Computer 可转发；与 sync 替身同形）。"""
        return CallToolResult(
            isError=False,
            content=[TextContent(type="text", text="mock tool result")],
        ).model_dump(mode="json")


class _SyncAuthRecordingNamespace(MockSyncSMCPNamespace):
    """sync 镜像：记录入房重放 + 强校验当前 token。"""

    def __init__(self, provider: _RotatingSyncTokenAuthProvider) -> None:
        super().__init__()
        self.auth_provider = provider
        self.join_record: list[tuple[str, dict]] = []
        self.join_event = threading.Event()
        self.connect_count = 0
        self.route_headers: list[str | None] = []

    def on_connect(self, sid: str, environ: dict, auth: dict | None = None) -> bool:  # type: ignore[override]
        result = super().on_connect(sid, environ, auth)
        self.connect_count += 1
        # 线上观测 provider headers 的实际值（与 async 镜像同口径）
        self.route_headers.append(environ.get("HTTP_X_ROUTE"))
        return result

    def on_server_join_office(self, sid: str, data: Any = None, *_extra: Any) -> Any:  # type: ignore[override]
        result = super().on_server_join_office(sid, data, *_extra)
        self.join_record.append((sid, dict(data or {})))
        self.join_event.set()
        return result


# ── Agent 侧：可轮换 token 的 provider ───────────────────────────────────────────
class _RotatingAgentAuth(DefaultAgentAuthProvider):
    """``get_connection_auth`` 每次返回 ``box["token"]`` 的**当前值**（模拟带 TTL 的签发器），并计数调用。"""

    def __init__(self, box: dict[str, str]) -> None:
        super().__init__(agent_id=_AGENT_NAME, office_id=_OFFICE)
        self.box = box
        self.auth_calls = 0
        self.header_calls = 0

    def get_connection_auth(self) -> dict[str, Any] | None:
        self.auth_calls += 1
        return {"token": self.box["token"]}

    def get_connection_headers(self) -> dict[str, str]:
        self.header_calls += 1
        return {"X-Route": self.box.get("route", "r1")}


# ── fixtures ───────────────────────────────────────────────────────────────────
@pytest.fixture
async def rotating_server(basic_server_port: int) -> AsyncGenerator[tuple[_RotatingTokenAuthProvider, _AuthRecordingNamespace], None]:
    sio = AsyncServer(
        async_mode="asgi",
        cors_allowed_origins="*",
        ping_timeout=10,
        ping_interval=10,
        async_handlers=True,
    )
    sio.eio.start_service_task = False
    provider = _RotatingTokenAuthProvider()
    ns = _AuthRecordingNamespace(provider)
    sio.register_namespace(ns)
    server = UvicornTestServer(ASGIApp(sio, socketio_path="/socket.io"), port=basic_server_port)
    await server.up()
    try:
        yield provider, ns
    finally:
        await server.down(force=True)


@pytest.fixture
def rotating_sync_server(sync_server_port: int) -> Iterator[tuple[_RotatingSyncTokenAuthProvider, _SyncAuthRecordingNamespace]]:
    sio = Server(
        cors_allowed_origins="*",
        ping_timeout=10,
        ping_interval=10,
        async_handlers=True,
    )
    sio.eio.start_service_task = False
    provider = _RotatingSyncTokenAuthProvider()
    ns = _SyncAuthRecordingNamespace(provider)
    sio.register_namespace(ns)

    class _ServerThread(threading.Thread):
        def __init__(self) -> None:
            super().__init__(daemon=True)
            self.server = make_server("127.0.0.1", sync_server_port, WSGIApp(sio, socketio_path="/socket.io"), threaded=True)

        def run(self) -> None:
            self.server.serve_forever()

        def stop(self) -> None:
            self.server.shutdown()

    thread = _ServerThread()
    thread.start()
    try:
        yield provider, ns
    finally:
        thread.stop()
        thread.join(timeout=5)


@pytest.fixture
def sync_server_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ── async 用例 ────────────────────────────────────────────────────────────────
async def _wait_for_new_sid(agent: AsyncSMCPAgentClient, first_sid: str, provider: _RotatingTokenAuthProvider) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _CONNECT_TIMEOUT
    while True:
        sid = agent.namespaces.get(SMCP_NAMESPACE)
        if sid is not None and sid != first_sid:
            return sid
        if loop.time() > deadline:
            raise AssertionError(
                "重连后命名空间未在期限内重建（服务端拒绝的 token 序列: "
                f"{provider.rejected}；已接受: {provider.accepted}）"
            )
        await asyncio.sleep(_WAIT_INTERVAL)


@pytest.mark.asyncio
async def test_async_agent_reconnect_uses_fresh_auth_token(
    rotating_server: tuple[_RotatingTokenAuthProvider, _AuthRecordingNamespace],
    basic_server_port: int,
) -> None:
    """async：token 轮换后自动重连必须携带新 token（B），新 SID 入房且工具可调用。"""
    provider, ns = rotating_server
    box = {"token": _TOKEN_A, "route": "r1"}
    agent = AsyncSMCPAgentClient(
        auth_provider=_RotatingAgentAuth(box),
        reconnection=True,
        reconnection_attempts=10,
        reconnection_delay=0.1,
        reconnection_delay_max=0.3,
    )
    try:
        await agent.connect_to_server(f"http://localhost:{basic_server_port}", socketio_path="/socket.io")
        first_sid = agent.namespaces[SMCP_NAMESPACE]
        await agent.join_office(_OFFICE, _AGENT_NAME, namespace=SMCP_NAMESPACE)
        await asyncio.wait_for(ns.joined.wait(), timeout=_CONNECT_TIMEOUT)
        assert provider.accepted == [_TOKEN_A], "首连必须携带 A"

        # 服务端与客户端同时轮换到 B（模拟 TTL 到期后的新签发）
        ns.joined.clear()  # 必须在断链前清：重放紧接重连完成，晚清会与重放竞态（假超时）
        provider.valid_token = _TOKEN_B
        box["token"] = _TOKEN_B
        ws = agent.eio.ws
        assert ws is not None
        await ws.close()

        new_sid = await _wait_for_new_sid(agent, first_sid, provider)
        assert new_sid != first_sid
        assert provider.accepted[-1] == _TOKEN_B, f"重连 CONNECT 未携带新 token：{provider.accepted}"
        assert provider.accepted.count(_TOKEN_A) == 1, "A 只应出现在首连"

        await asyncio.wait_for(ns.joined.wait(), timeout=_CONNECT_TIMEOUT)
        assert ns.join_record[-1][0] == new_sid, "重放的 join 必须来自重连后的新 SID"

        result = await agent.emit_tool_call(computer="any", tool_name="echo", params={}, timeout=5)
        assert result.isError is False, "重连后工具调用必须成功"
    finally:
        await agent.disconnect()


# ── sync 用例 ─────────────────────────────────────────────────────────────────
def _wait_until(predicate: Any, message: Any, timeout: float = _CONNECT_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(message() if callable(message) else message)
        time.sleep(_WAIT_INTERVAL)


def test_sync_agent_reconnect_uses_fresh_auth_token(
    rotating_sync_server: tuple[_RotatingSyncTokenAuthProvider, _SyncAuthRecordingNamespace],
    sync_server_port: int,
) -> None:
    """sync：token 轮换后自动重连必须携带新 token（B），新 SID 入房且工具可调用。"""
    provider, ns = rotating_sync_server
    box = {"token": _TOKEN_A, "route": "r1"}
    agent = SMCPAgentClient(
        auth_provider=_RotatingAgentAuth(box),
        reconnection=True,
        reconnection_attempts=10,
        reconnection_delay=0.1,
        reconnection_delay_max=0.3,
    )
    try:
        agent.connect_to_server(f"http://localhost:{sync_server_port}", socketio_path="/socket.io")
        first_sid = agent.namespaces[SMCP_NAMESPACE]
        agent.join_office(_OFFICE, _AGENT_NAME, namespace=SMCP_NAMESPACE)
        assert ns.join_event.wait(timeout=_CONNECT_TIMEOUT), "首连入房未被服务端收到"
        assert provider.accepted == [_TOKEN_A], "首连必须携带 A"

        ns.join_event.clear()  # 必须在断链前清：重放紧接重连完成，晚清会与重放竞态（假超时）
        provider.valid_token = _TOKEN_B
        box["token"] = _TOKEN_B
        ws = agent.eio.ws
        assert ws is not None, "握手后应已升级 websocket"
        # sync 断链用 abort()：close() 走优雅握手，与服务端读循环有竞态（实测 ~12% 不触发重连）
        ws.abort()

        _wait_until(
            lambda: agent.namespaces.get(SMCP_NAMESPACE) not in (None, first_sid),
            lambda: (
                "重连后命名空间未在期限内重建（服务端拒绝的 token 序列: "
                f"{provider.rejected}；已接受: {provider.accepted}）"
            ),
        )
        new_sid = agent.namespaces[SMCP_NAMESPACE]
        assert new_sid != first_sid
        assert provider.accepted[-1] == _TOKEN_B, f"重连 CONNECT 未携带新 token：{provider.accepted}"
        assert provider.accepted.count(_TOKEN_A) == 1, "A 只应出现在首连"

        assert ns.join_event.wait(timeout=_CONNECT_TIMEOUT), "重连后未重放入房"
        assert ns.join_record[-1][0] == new_sid, "重放的 join 必须来自重连后的新 SID"

        result = agent.emit_tool_call(computer="any", tool_name="echo", params={}, timeout=5)
        assert result.isError is False, "重连后工具调用必须成功"
    finally:
        agent.disconnect()


# ── provider 异常语义（版本无关终态；#316 预检订正第 2 条） ────────────────────
class _FlakyAgentAuth(_RotatingAgentAuth):
    """可注入「瞬时失败」的 provider：失败时抛 socketio ``ConnectionError``（重连循环文档化会吞并重试）。"""

    def __init__(self, box: dict[str, str]) -> None:
        super().__init__(box)
        self.fail_next_auth = 0

    def get_connection_auth(self) -> dict[str, Any] | None:
        self.auth_calls += 1
        if self.fail_next_auth > 0:
            self.fail_next_auth -= 1
            raise SioConnectionError("signer temporarily unavailable")
        return {"token": self.box["token"]}


@pytest.mark.asyncio
async def test_async_transient_auth_failure_self_heals(
    rotating_server: tuple[_RotatingTokenAuthProvider, _AuthRecordingNamespace],
    basic_server_port: int,
) -> None:
    """瞬时 provider 失败（一次）→ socketio 有界重试 → 下一次用新 token B 自愈。"""
    provider, ns = rotating_server
    box = {"token": _TOKEN_A, "route": "r1"}
    auth = _FlakyAgentAuth(box)
    agent = AsyncSMCPAgentClient(
        auth_provider=auth,
        reconnection=True,
        reconnection_attempts=10,
        reconnection_delay=0.1,
        reconnection_delay_max=0.3,
    )
    try:
        await agent.connect_to_server(f"http://localhost:{basic_server_port}", socketio_path="/socket.io")
        first_sid = agent.namespaces[SMCP_NAMESPACE]
        await agent.join_office(_OFFICE, _AGENT_NAME, namespace=SMCP_NAMESPACE)
        await asyncio.wait_for(ns.joined.wait(), timeout=_CONNECT_TIMEOUT)

        ns.joined.clear()
        provider.valid_token = _TOKEN_B
        box["token"] = _TOKEN_B
        auth.fail_next_auth = 1  # 第一次重连尝试 provider 抛错
        ws = agent.eio.ws
        assert ws is not None
        await ws.close()

        new_sid = await _wait_for_new_sid(agent, first_sid, provider)
        assert provider.accepted[-1] == _TOKEN_B
        await asyncio.wait_for(ns.joined.wait(), timeout=_CONNECT_TIMEOUT)
        assert ns.join_record[-1][0] == new_sid
    finally:
        await agent.disconnect()


def test_sync_transient_auth_failure_self_heals(
    rotating_sync_server: tuple[_RotatingSyncTokenAuthProvider, _SyncAuthRecordingNamespace],
    sync_server_port: int,
) -> None:
    """sync 镜像：瞬时 provider 失败 → 有界重试 → 新 token 自愈。"""
    provider, ns = rotating_sync_server
    box = {"token": _TOKEN_A, "route": "r1"}
    auth = _FlakyAgentAuth(box)
    agent = SMCPAgentClient(
        auth_provider=auth,
        reconnection=True,
        reconnection_attempts=10,
        reconnection_delay=0.1,
        reconnection_delay_max=0.3,
    )
    try:
        agent.connect_to_server(f"http://localhost:{sync_server_port}", socketio_path="/socket.io")
        first_sid = agent.namespaces[SMCP_NAMESPACE]
        agent.join_office(_OFFICE, _AGENT_NAME, namespace=SMCP_NAMESPACE)
        assert ns.join_event.wait(timeout=_CONNECT_TIMEOUT), "首连入房未被服务端收到"

        ns.join_event.clear()
        provider.valid_token = _TOKEN_B
        box["token"] = _TOKEN_B
        auth.fail_next_auth = 1
        ws = agent.eio.ws
        assert ws is not None
        ws.abort()

        _wait_until(
            lambda: agent.namespaces.get(SMCP_NAMESPACE) not in (None, first_sid),
            lambda: (
                "瞬时 provider 失败后未自愈（服务端拒绝序列: "
                f"{provider.rejected}；已接受: {provider.accepted}）"
            ),
        )
        assert provider.accepted[-1] == _TOKEN_B
        assert ns.join_event.wait(timeout=_CONNECT_TIMEOUT), (
            f"重连后未重放入房：desired={getattr(agent, '_desired_office', None)} join_record={ns.join_record}"
        )
    finally:
        agent.disconnect()


@pytest.mark.asyncio
async def test_async_first_connect_provider_error_terminal_state(
    rotating_server: tuple[_RotatingTokenAuthProvider, _AuthRecordingNamespace],
    basic_server_port: int,
) -> None:
    """首次连接时 provider 抛错：连接失败、错误文本不含 secret；不断言 provider 原类型/文案（版本无关）。"""
    provider, ns = rotating_server
    box = {"token": _TOKEN_A, "route": "r1"}
    auth = _FlakyAgentAuth(box)
    auth.fail_next_auth = 1
    agent = AsyncSMCPAgentClient(auth_provider=auth)
    try:
        with pytest.raises(Exception) as exc_info:
            await agent.connect_to_server(f"http://localhost:{basic_server_port}", socketio_path="/socket.io")
        text = str(exc_info.value)
        assert _TOKEN_A not in text and _TOKEN_B not in text, f"错误文本不得含 secret：{text}"
        assert SMCP_NAMESPACE not in agent.namespaces, "连接失败后不得留下已连接命名空间"
        # provider 专属可观测（防「fixture 起不来 / 端口失败」也绿）：provider 确实被求值过，
        # 且服务端从未收到 namespace CONNECT（auth 建链前/时失败）。
        assert auth.auth_calls >= 1, "provider 必须被实际调用（否则不是 provider 抛错场景）"
        assert ns.connect_count == 0, "provider 抛错时服务端不得看到 namespace CONNECT"
    finally:
        await agent.disconnect()


# ── 🔴 重连循环内的「循环外异常类型」（审查）：必须被规整 → 有界重试自愈 ─────────
class _LoopExternalFailureHeadersAuth(_RotatingAgentAuth):
    """``get_connection_headers`` 抛出传输族异常（``TimeoutError``，不在 HANDSHAKE 首分支内）。"""

    def __init__(self, box: dict[str, str]) -> None:
        super().__init__(box)
        self.fail_next_headers = 0

    def get_connection_headers(self) -> dict[str, str]:
        self.header_calls += 1
        if self.fail_next_headers > 0:
            self.fail_next_headers -= 1
            # TimeoutError：属 SDK 传输族 allow-list，但不是 socketio 重连循环
            # ``except (ConnectionError, ValueError)`` 的内建 ConnectionError ⇒ 未规整时会杀死线程/任务。
            raise TimeoutError("signer transport temporarily down")
        return {"X-Route": self.box.get("route", "r1")}


@pytest.mark.asyncio
async def test_async_reconnect_headers_loop_external_error_self_heals(
    rotating_server: tuple[_RotatingTokenAuthProvider, _AuthRecordingNamespace],
    basic_server_port: int,
) -> None:
    """async：重连尝试中 headers 抛循环外异常 → 规整为 ConnectionError → 有界重试 → 用 B 自愈。"""
    provider, ns = rotating_server
    box = {"token": _TOKEN_A, "route": "r1"}
    auth = _LoopExternalFailureHeadersAuth(box)
    agent = AsyncSMCPAgentClient(
        auth_provider=auth,
        reconnection=True,
        reconnection_attempts=10,
        reconnection_delay=0.1,
        reconnection_delay_max=0.3,
    )
    try:
        await agent.connect_to_server(f"http://localhost:{basic_server_port}", socketio_path="/socket.io")
        first_sid = agent.namespaces[SMCP_NAMESPACE]
        await agent.join_office(_OFFICE, _AGENT_NAME, namespace=SMCP_NAMESPACE)
        await asyncio.wait_for(ns.joined.wait(), timeout=_CONNECT_TIMEOUT)

        ns.joined.clear()
        provider.valid_token = _TOKEN_B
        box["token"] = _TOKEN_B
        box["route"] = "r2"
        auth.fail_next_headers = 1
        ws = agent.eio.ws
        assert ws is not None
        await ws.close()

        new_sid = await _wait_for_new_sid(agent, first_sid, provider)
        assert provider.accepted[-1] == _TOKEN_B
        await asyncio.wait_for(ns.joined.wait(), timeout=_CONNECT_TIMEOUT)
        assert ns.join_record[-1][0] == new_sid, "循环外异常后必须仍能入房（重连任务不得死亡）"
        # 自证：注入的 headers 失败确实被消费、且 headers 被多次求值（不是一次性缓存）
        assert auth.fail_next_headers == 0, "注入的 headers 失败未被消费（用例未覆盖 OSError 路径）"
        assert auth.header_calls >= 2, "headers 必须随每次连接尝试重新求值"
        # 线上观测：首连 CONNECT 带 r1，自愈后的重连 CONNECT 必须带**当前** r2（杀「只缓存首连 headers」错修）
        assert ns.route_headers[0] == "r1", f"首连 CONNECT 的 X-Route 必须是 r1（实际: {ns.route_headers}）"
        assert ns.route_headers[-1] == "r2", f"重连 CONNECT 必须携带 provider 当前 headers（实际: {ns.route_headers}）"
    finally:
        await agent.disconnect()


def test_sync_reconnect_headers_loop_external_error_self_heals(
    rotating_sync_server: tuple[_RotatingSyncTokenAuthProvider, _SyncAuthRecordingNamespace],
    sync_server_port: int,
) -> None:
    """sync 镜像：headers 循环外异常 → 规整 → 有界重试 → 自愈（重连线程不得死亡）。"""
    provider, ns = rotating_sync_server
    box = {"token": _TOKEN_A, "route": "r1"}
    auth = _LoopExternalFailureHeadersAuth(box)
    agent = SMCPAgentClient(
        auth_provider=auth,
        reconnection=True,
        reconnection_attempts=10,
        reconnection_delay=0.1,
        reconnection_delay_max=0.3,
    )
    try:
        agent.connect_to_server(f"http://localhost:{sync_server_port}", socketio_path="/socket.io")
        first_sid = agent.namespaces[SMCP_NAMESPACE]
        agent.join_office(_OFFICE, _AGENT_NAME, namespace=SMCP_NAMESPACE)
        assert ns.join_event.wait(timeout=_CONNECT_TIMEOUT), "首连入房未被服务端收到"

        ns.join_event.clear()
        provider.valid_token = _TOKEN_B
        box["token"] = _TOKEN_B
        box["route"] = "r2"
        auth.fail_next_headers = 1
        ws = agent.eio.ws
        assert ws is not None
        ws.abort()

        _wait_until(
            lambda: agent.namespaces.get(SMCP_NAMESPACE) not in (None, first_sid),
            lambda: (
                "循环外异常后重连线程死亡/未自愈（服务端拒绝序列: "
                f"{provider.rejected}；已接受: {provider.accepted}）"
            ),
        )
        assert provider.accepted[-1] == _TOKEN_B
        assert ns.join_event.wait(timeout=_CONNECT_TIMEOUT), "循环外异常后必须仍能入房"
        assert auth.fail_next_headers == 0, "注入的 headers 失败未被消费（用例未覆盖 OSError 路径）"
        assert auth.header_calls >= 2, "headers 必须随每次连接尝试重新求值"
        # 线上观测（sync 镜像）：首连 r1，自愈后的重连 CONNECT 必须带当前 r2
        assert ns.route_headers[0] == "r1", f"首连 CONNECT 的 X-Route 必须是 r1（实际: {ns.route_headers}）"
        assert ns.route_headers[-1] == "r2", f"重连 CONNECT 必须携带 provider 当前 headers（实际: {ns.route_headers}）"
    finally:
        agent.disconnect()
