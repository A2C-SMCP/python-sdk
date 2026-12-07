# -*- coding: utf-8 -*-
"""
v0.5.0 审查 🔴5 / Y10：socketio 自动重连窗口的两条停止路径（三个客户端各测一遍）。

驱动的是**上游真实的** ``_handle_reconnect`` 循环（只把上游 ``connect`` 换成受控桩），因为缺陷恰恰长在
「SDK 覆写 ↔ 上游循环」的接缝上：

- 🔴5：重连窗口内宿主调 ``disconnect()`` —— 上游实现是空操作（不置 ``_reconnect_abort``、不触发钩子）⇒
  重连不停、意图不清、稍后自动回旧房。断言**机制**（重连任务真的结束 + 之后不再尝试）与**终态**（意图清空）。
- Y10：重连尝试撞上 4008 —— Computer 的 ``ProtocolVersionError`` 逃出循环（任务带异常死亡、意图永久残留）；
  Agent 的 4008 被当普通 ``ConnectionError`` 吞掉 ⇒ 无限重试。断言：恰一次尝试即停、任务正常结束、意图清空。

Drives socketio's real reconnect loop with a stubbed upstream ``connect`` for all three clients.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any
from unittest.mock import MagicMock

import pytest
from engineio.exceptions import ConnectionError as EngineConnError
from socketio import AsyncClient, Client
from socketio.exceptions import ConnectionError as SioConnError

from a2c_smcp.agent.auth import DefaultAgentAuthProvider
from a2c_smcp.agent.client import AsyncSMCPAgentClient
from a2c_smcp.agent.sync_client import SMCPAgentClient
from a2c_smcp.computer.computer import Computer
from a2c_smcp.computer.socketio.client import SMCPComputerClient
from a2c_smcp.smcp import SMCP_NAMESPACE
from a2c_smcp.utils.reconnect import (
    forget_finished_reconnect_task,
    in_reconnect_loop,
    is_transient_transport_error,
    normalize_loop_external_error,
)

_DEADLINE = 3.0
_QUIESCENCE = 0.2
_RECONNECT_KW: dict[str, Any] = {
    "reconnection": True,
    "reconnection_attempts": 0,  # 0 = 不限（上游缺省）——Y10 无限重试的真实形态
    "reconnection_delay": 0.01,
    "reconnection_delay_max": 0.02,
    "randomization_factor": 0,
}


def _sio_4008() -> SioConnError:
    """engineio 在 HTTP 400 时的真实异常链：socketio ConnectionError.__cause__ = engineio(msg, body)。"""
    e = SioConnError("Unexpected status code 400 in server response")
    e.__cause__ = EngineConnError(
        "Unexpected status code 400 in server response",
        {"code": 4008, "message": "Protocol version mismatch", "server_version": "9.9.0", "client_version": "0.0.0"},
    )
    return e


def _prime_connection_args(client: Any) -> None:
    """上游重连循环复用首连参数；单测不走首连，手工补齐。"""
    client.connection_url = "http://127.0.0.1:1"
    client.connection_headers = {}
    client.connection_auth = None
    client.connection_transports = None
    client.connection_namespaces = [SMCP_NAMESPACE]
    client.socketio_path = "socket.io"


def _make_computer() -> SMCPComputerClient:
    computer = MagicMock(spec=Computer)
    computer.name = "reconnect-computer"
    client = SMCPComputerClient(computer=computer, **_RECONNECT_KW)
    client.office_id = "officeA"  # 传输中断且会重连 ⇒ desired 保留（#203）
    return client


def _make_async_agent() -> AsyncSMCPAgentClient:
    client = AsyncSMCPAgentClient(auth_provider=DefaultAgentAuthProvider(agent_id="a", office_id="officeA"), **_RECONNECT_KW)
    client._desired_office = ("officeA", "agent-1")
    return client


def _make_sync_agent() -> SMCPAgentClient:
    client = SMCPAgentClient(auth_provider=DefaultAgentAuthProvider(agent_id="a", office_id="officeA"), **_RECONNECT_KW)
    client._desired_office = ("officeA", "agent-1")
    return client


def _async_intent(client: Any) -> Any:
    return client.office_id if isinstance(client, SMCPComputerClient) else client._desired_office


# ── 🔴5 async：Computer + Agent ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [_make_computer, _make_async_agent], ids=["computer", "async-agent"])
async def test_async_disconnect_during_reconnect_window_aborts_reconnect(factory: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """重连窗口内 ``disconnect()`` ⇒ 重连任务结束、此后零尝试、入房意图清空。"""
    attempts: list[float] = []

    async def failing_connect(self: Any, *args: Any, **kwargs: Any) -> None:
        attempts.append(time.monotonic())
        raise SioConnError("server unreachable")

    monkeypatch.setattr(AsyncClient, "connect", failing_connect)
    client = factory()
    _prime_connection_args(client)
    client._reconnect_task = asyncio.ensure_future(client._handle_reconnect())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DEADLINE
    while len(attempts) < 2:  # 确证已处于「重连窗口」（至少两次失败尝试）
        assert loop.time() < deadline, "夹具失效：重连循环未发起尝试"
        await asyncio.sleep(0.005)
    assert not client.connected

    await asyncio.wait_for(client.disconnect(), timeout=_DEADLINE)

    # 机制断言：重连任务**真的**结束（上游 disconnect 在窗口内是空操作 ⇒ 缺覆写时任务仍在跑）
    assert client._reconnect_task.done(), "disconnect() 必须中止在途自动重连"
    assert client._reconnect_task.exception() is None
    settled = len(attempts)
    await asyncio.sleep(_QUIESCENCE)
    assert len(attempts) == settled, "中止后不得再有重连尝试"
    # 终态断言：意图清空 ⇒ 即便此后重连，也不会回旧房
    assert _async_intent(client) is None, "手工断开必须清空入房意图"


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [_make_computer, _make_async_agent], ids=["computer", "async-agent"])
async def test_async_disconnect_outside_reconnect_window_keeps_upstream_semantics(factory: Any) -> None:
    """**负对照**：无在途重连时 ``disconnect()`` 原样走上游、不动入房意图（首连失败的内部清理即走这里，
    宿主预置的意图须保留给重试）。防「一律清意图」的过度实现。"""
    client = factory()
    await client.disconnect()
    assert _async_intent(client) is not None


# ── 🔴5 sync：Agent ────────────────────────────────────────────────────────────


def test_sync_disconnect_during_reconnect_window_aborts_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[float] = []

    def failing_connect(self: Any, *args: Any, **kwargs: Any) -> None:
        attempts.append(time.monotonic())
        raise SioConnError("server unreachable")

    monkeypatch.setattr(Client, "connect", failing_connect)
    client = _make_sync_agent()
    _prime_connection_args(client)
    task = threading.Thread(target=client._handle_reconnect, daemon=True)
    client._reconnect_task = task
    task.start()
    deadline = time.monotonic() + _DEADLINE
    while len(attempts) < 2:
        assert time.monotonic() < deadline, "夹具失效：重连循环未发起尝试"
        time.sleep(0.005)

    client.disconnect()

    assert not task.is_alive(), "disconnect() 必须中止在途自动重连"
    settled = len(attempts)
    time.sleep(_QUIESCENCE)
    assert len(attempts) == settled, "中止后不得再有重连尝试"
    assert client._desired_office is None, "手工断开必须清空入房意图"


# ── Y10：重连尝试撞上 4008 ⇒ 恰一次即停 ─────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [_make_computer, _make_async_agent], ids=["computer", "async-agent"])
async def test_async_4008_during_reconnect_stops_the_loop_and_clears_intent(factory: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[int] = []

    async def version_rejected(self: Any, *args: Any, **kwargs: Any) -> None:
        attempts.append(1)
        raise _sio_4008()

    monkeypatch.setattr(AsyncClient, "connect", version_rejected)
    client = factory()
    _prime_connection_args(client)
    task = asyncio.ensure_future(client._handle_reconnect())
    client._reconnect_task = task

    await asyncio.wait_for(asyncio.wait({task}), timeout=_DEADLINE)
    assert task.done(), "4008 必须终止重连（Agent 缺修复时无限重试 ⇒ 超时）"
    # Computer 缺修复时 ProtocolVersionError 逃出循环 ⇒ 任务带异常死亡、``__disconnect_final`` 不触发
    assert task.exception() is None, f"4008 不得让重连任务带异常死亡：{task.exception()!r}"
    assert attempts == [1], f"4008 不得重试（versioning.md §4），实得 {len(attempts)} 次"
    assert _async_intent(client) is None, "重连彻底放弃 ⇒ 入房意图必须清空（经 __disconnect_final）"


def test_sync_4008_during_reconnect_stops_the_loop_and_clears_intent(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[int] = []

    def version_rejected(self: Any, *args: Any, **kwargs: Any) -> None:
        attempts.append(1)
        raise _sio_4008()

    monkeypatch.setattr(Client, "connect", version_rejected)
    client = _make_sync_agent()
    _prime_connection_args(client)
    task = threading.Thread(target=client._handle_reconnect, daemon=True)
    client._reconnect_task = task
    task.start()
    task.join(_DEADLINE)

    assert not task.is_alive(), "4008 必须终止重连（缺修复时无限重试）"
    assert attempts == [1]
    assert client._desired_office is None


@pytest.mark.asyncio
async def test_computer_non_version_handshake_error_in_reconnect_loop_keeps_retrying(monkeypatch: pytest.MonkeyPatch) -> None:
    """裸 ``RuntimeError``（``HANDSHAKE_CONNECT_ERRORS`` 成员，如 aiohttp「Connection closed.」）在重连循环内
    被规整为 ``ConnectionError`` ⇒ 循环照常退避重试（而不是带异常死亡），且**不**清意图。"""
    attempts: list[int] = []

    async def flaky(self: Any, *args: Any, **kwargs: Any) -> None:
        attempts.append(1)
        if len(attempts) < 3:
            raise RuntimeError("Connection closed.")
        self.connected = True  # 第三次「成功」

    monkeypatch.setattr(AsyncClient, "connect", flaky)
    client = _make_computer()
    _prime_connection_args(client)
    task = asyncio.ensure_future(client._handle_reconnect())
    client._reconnect_task = task
    await asyncio.wait_for(asyncio.wait({task}), timeout=_DEADLINE)

    assert task.exception() is None, "非 4008 握手错误不得杀死重连任务"
    assert len(attempts) == 3
    assert client.office_id == "officeA", "瞬时失败不得清意图（重连成功后由连接钩子回房）"


# ── forget_finished_reconnect_task ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_finished_reconnect_task_is_forgotten_on_next_connect_entry() -> None:
    """上游只在重连**成功**时清 ``_reconnect_task``；中止 / 放弃后残留的已结束任务会让同一客户端再连之后的
    掉线**永不自动重连**（``_handle_eio_disconnect`` 以 ``not self._reconnect_task`` 为启动条件）。"""
    client = _make_computer()
    finished = asyncio.ensure_future(asyncio.sleep(0))
    await finished
    client._reconnect_task = finished
    forget_finished_reconnect_task(client)
    assert client._reconnect_task is None

    alive = asyncio.ensure_future(asyncio.sleep(10))
    client._reconnect_task = alive
    forget_finished_reconnect_task(client)
    assert client._reconnect_task is alive, "在途任务不得被丢弃"
    alive.cancel()


# ── 🔴5 复审：中止期间在途尝试恰好成功 / 中止等待有上界 ─────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [_make_computer, _make_async_agent], ids=["computer", "async-agent"])
async def test_async_inflight_attempt_succeeding_during_abort_still_ends_disconnected(
    factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """中止位只在两次尝试之间检查——在途那次可能恰好成功。要求：意图**先于**成功被清（连接钩子不会回房），
    且收敛后仍真正断开（上游 ``disconnect`` 在任务结束**之后**被调用）。"""
    order: list[str] = []
    calls = 0

    async def connect(self: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SioConnError("server unreachable")
        while not self._reconnect_abort.is_set():  # 在途尝试：直到宿主已发起中止才「成功」
            await asyncio.sleep(0.005)
        order.append(f"attempt-succeeded(intent={_async_intent(self)!r})")

    real_disconnect = AsyncClient.disconnect

    async def spy_disconnect(self: Any) -> None:
        order.append(f"upstream-disconnect(task_done={self._reconnect_task is None or self._reconnect_task.done()})")
        await real_disconnect(self)

    monkeypatch.setattr(AsyncClient, "connect", connect)
    monkeypatch.setattr(AsyncClient, "disconnect", spy_disconnect)
    client = factory()
    _prime_connection_args(client)
    client._reconnect_task = asyncio.ensure_future(client._handle_reconnect())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DEADLINE
    while calls < 2:
        assert loop.time() < deadline, "夹具失效：未进入第二次尝试"
        await asyncio.sleep(0.005)

    await asyncio.wait_for(client.disconnect(), timeout=_DEADLINE)

    assert order == ["attempt-succeeded(intent=None)", "upstream-disconnect(task_done=True)"], order


def test_sync_inflight_attempt_succeeding_during_abort_still_ends_disconnected(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    calls = 0

    def connect(self: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SioConnError("server unreachable")
        while not self._reconnect_abort.is_set():
            time.sleep(0.005)
        order.append(f"attempt-succeeded(intent={self._desired_office!r})")

    real_disconnect = Client.disconnect

    def spy_disconnect(self: Any) -> None:
        task = self._reconnect_task
        order.append(f"upstream-disconnect(task_done={task is None or not task.is_alive()})")
        real_disconnect(self)

    monkeypatch.setattr(Client, "connect", connect)
    monkeypatch.setattr(Client, "disconnect", spy_disconnect)
    client = _make_sync_agent()
    _prime_connection_args(client)
    task = threading.Thread(target=client._handle_reconnect, daemon=True)
    client._reconnect_task = task
    task.start()
    deadline = time.monotonic() + _DEADLINE
    while calls < 2:
        assert time.monotonic() < deadline, "夹具失效：未进入第二次尝试"
        time.sleep(0.005)

    client.disconnect()

    assert order == ["attempt-succeeded(intent=None)", "upstream-disconnect(task_done=True)"], order


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [_make_computer, _make_async_agent], ids=["computer", "async-agent"])
async def test_async_abort_wait_is_bounded(factory: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """在途尝试卡死（黑洞地址 / 慢握手）时，中止等待有上界：到点返回，意图已清、中止位仍置位。"""
    import a2c_smcp.utils.reconnect as reconnect_mod

    monkeypatch.setattr(reconnect_mod, "_ABORT_WAIT_TIMEOUT", 0.2)
    calls = 0
    hang = asyncio.Event()

    async def connect(self: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SioConnError("server unreachable")
        await hang.wait()  # 永不返回（直到测试收尾放行）
        raise SioConnError("released")

    monkeypatch.setattr(AsyncClient, "connect", connect)
    client = factory()
    _prime_connection_args(client)
    task = asyncio.ensure_future(client._handle_reconnect())
    client._reconnect_task = task
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DEADLINE
    while calls < 2:
        assert loop.time() < deadline, "夹具失效：未进入第二次尝试"
        await asyncio.sleep(0.005)
    try:
        started = loop.time()
        await asyncio.wait_for(client.disconnect(), timeout=_DEADLINE)
        assert loop.time() - started < 1.0, "中止等待必须有上界"
        assert _async_intent(client) is None
        assert client._reconnect_abort.is_set(), "到点返回后中止位须保持置位（循环下一拍中止）"
    finally:
        hang.set()
        await asyncio.wait_for(asyncio.wait({task}), timeout=_DEADLINE)
    assert calls == 2, "放行后循环看到中止位即停，不得再尝试"


def test_sync_abort_wait_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    import a2c_smcp.utils.reconnect as reconnect_mod

    monkeypatch.setattr(reconnect_mod, "_ABORT_WAIT_TIMEOUT", 0.2)
    calls = 0
    hang = threading.Event()

    def connect(self: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SioConnError("server unreachable")
        hang.wait()
        raise SioConnError("released")

    monkeypatch.setattr(Client, "connect", connect)
    client = _make_sync_agent()
    _prime_connection_args(client)
    task = threading.Thread(target=client._handle_reconnect, daemon=True)
    client._reconnect_task = task
    task.start()
    deadline = time.monotonic() + _DEADLINE
    while calls < 2:
        assert time.monotonic() < deadline, "夹具失效：未进入第二次尝试"
        time.sleep(0.005)
    try:
        started = time.monotonic()
        client.disconnect()
        assert time.monotonic() - started < 1.0, "中止等待必须有上界"
        assert client._desired_office is None
        assert client._reconnect_abort.is_set()
    finally:
        hang.set()
        task.join(_DEADLINE)
    assert not task.is_alive()
    assert calls == 2


def test_in_reconnect_loop_reconnecting_clients_fallback_before_task_assignment() -> None:
    """#316 竞态兜底：``_reconnect_task`` 尚未赋值时，以**上游 ``reconnecting_clients`` 列表**识别循环.

    上游 ``_handle_reconnect`` 进入循环时、首拍 ``connect()`` 之前就把自身 append 到
    ``socketio.base_client.reconnecting_clients``；而 ``_reconnect_task`` 是在
    ``start_background_task(...)`` **之后**才赋值——sync 线程可能因随机负延迟在赋值前进入
    ``connect()``，只靠任务身份会把这次调用误判成「首连」（异常规整失效、重连线程死亡）。
    兜底按**对象身份**查该列表；不能用「列表非空」代替（多客户端并存时误判）。
    """
    from socketio import base_client

    class _Client:
        _reconnect_task = None

    client = _Client()
    other = _Client()
    try:
        # 正对照：本客户端在列表中（赋值前的真实上游状态，5.13/5.14.3/5.17 均如此）⇒ 判为循环内
        base_client.reconnecting_clients.append(client)
        assert in_reconnect_loop(client) is True

        # 负对照：只有**其它**客户端在列表中 ⇒ 按身份不得误判；空表同样不得误判
        base_client.reconnecting_clients.remove(client)
        base_client.reconnecting_clients.append(other)
        assert in_reconnect_loop(client) is False
        base_client.reconnecting_clients.remove(other)
        assert in_reconnect_loop(client) is False
    finally:
        for c in (client, other):
            while c in base_client.reconnecting_clients:
                base_client.reconnecting_clients.remove(c)


# ── #316：catch-all 规整的**传输族 allow-list**（审查：编程错误 / 本地错误必须可见） ──────────
def test_is_transient_transport_error_allow_list() -> None:
    """只放行传输族：``ConnectionError``/``TimeoutError`` + httpx/httpcore/requests/urllib3/aiohttp 模块内异常.

    裸 ``OSError`` 的其它子类（``FileNotFoundError`` / ``PermissionError``）与 ``TypeError`` /
    ``AttributeError`` / 任意自定义异常 ⇒ ``False``（不得把本地错误 / 编程错误吞成无限重试）。
    """
    assert is_transient_transport_error(TimeoutError("slow")) is True
    # 内建 ConnectionError 及其子类（ConnectionResetError 等）；socket.timeout 在 3.10+ 即 TimeoutError
    assert is_transient_transport_error(ConnectionError("reset")) is True
    assert is_transient_transport_error(ConnectionResetError("reset")) is True

    def _fake(name: str, module: str) -> BaseException:
        return type(name, (Exception,), {"__module__": module})()

    for root in ("httpx", "httpcore", "requests", "urllib3", "aiohttp"):
        assert is_transient_transport_error(_fake("Boom", f"{root}._client")) is True, root
    # 顶层包前缀匹配而非子串包含（"myhttpx" 不在 allow-list）
    assert is_transient_transport_error(_fake("Boom", "myhttpx.client")) is False
    # 已知边界：裸 OSError 的本地错误子类不放行（重试不会自愈）
    assert is_transient_transport_error(OSError("boom")) is False
    assert is_transient_transport_error(FileNotFoundError("token file missing")) is False
    assert is_transient_transport_error(PermissionError("token file unreadable")) is False
    # 非传输族：编程错误可见
    assert is_transient_transport_error(TypeError("signature drift")) is False
    assert is_transient_transport_error(AttributeError("gone")) is False
    assert is_transient_transport_error(RuntimeError("custom")) is False


def test_normalize_loop_external_error_only_inside_loop_and_transport_family() -> None:
    """三态：循环内传输族 → ``ConnectionError``（可重试）；循环外 / 循环内非传输族 → ``None``（原样抛）."""
    import logging

    logger = logging.getLogger(__name__)

    async def _body() -> None:
        client = MagicMock()
        # ① 循环内（当前任务即 _reconnect_task）+ 传输族 ⇒ 规整，且 WARNING 带异常类型名
        client._reconnect_task = asyncio.current_task()
        err = normalize_loop_external_error(client, TimeoutError("signer down"), logger)
        assert isinstance(err, SioConnError)
        assert "TimeoutError" in str(err)

        # ② 循环内 + 非传输族（编程错误 / 本地 OSError 子类）⇒ None，让 traceback 逃出（审查 🔴 关注点）
        assert normalize_loop_external_error(client, TypeError("signature drift"), logger) is None
        assert normalize_loop_external_error(client, FileNotFoundError("token file missing"), logger) is None

        # ③ 循环外（首连 / 宿主手工连接）⇒ None，原生透传契约不变（即使异常是传输族）
        client._reconnect_task = None
        assert normalize_loop_external_error(client, TimeoutError("dial fail"), logger) is None

    asyncio.run(_body())


# ── #316 审查 🔴：重连循环异常逃出后 `reconnecting_clients` 陈旧条目必须被清理 ──────────────
def _die_sync_reconnect_loop(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """用**真实上游循环**制造「异常逃出 ⇒ 注册表残留」：connect 抛非传输族 TypeError（SDK 刻意放行）."""

    def _dying_connect(self: Any, *args: Any, **kwargs: Any) -> None:
        raise TypeError("programming error escapes the reconnect loop")

    monkeypatch.setattr(Client, "connect", _dying_connect)
    _prime_connection_args(client)
    task = threading.Thread(target=client._handle_reconnect, daemon=True)
    client._reconnect_task = task
    task.start()
    task.join(_DEADLINE)
    assert not task.is_alive(), "夹具失效：重连循环未在期限内死亡"


async def _die_async_reconnect_loop(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """async 镜像：真实 ``_handle_reconnect`` 因 TypeError 逃出（上游无 try/finally，remove 被跳过）。"""

    async def _dying_connect(self: Any, *args: Any, **kwargs: Any) -> None:
        raise TypeError("programming error escapes the reconnect loop")

    monkeypatch.setattr(AsyncClient, "connect", _dying_connect)
    _prime_connection_args(client)
    client._reconnect_task = asyncio.ensure_future(client._handle_reconnect())
    with pytest.raises(TypeError):
        await asyncio.wait_for(client._reconnect_task, timeout=_DEADLINE)


def _clean_registry(client: Any) -> None:
    from socketio import base_client

    base_client.reconnecting_clients[:] = [c for c in base_client.reconnecting_clients if c is not client]


def test_sync_stale_reconnecting_clients_entry_purged_on_forget(monkeypatch: pytest.MonkeyPatch) -> None:
    """上游 ``_handle_reconnect`` 无 try/finally：异常逃出后注册表残留必须在下一次 connect 入口清除.

    若只清死任务引用，``_in_reconnecting_clients`` 会把该 client 永久当成「重连中」⇒ 后续手工连接被
    误判（4008 不再还原为 ``ProtocolVersionError``、传输异常被错误规整）。本用例确定性复现（非概率压力）。
    """
    from socketio import base_client

    client = _make_sync_agent()
    try:
        _die_sync_reconnect_loop(client, monkeypatch)
        assert any(c is client for c in base_client.reconnecting_clients), "夹具失效：上游未留下残留条目"
        assert client._reconnect_task is not None and not client._reconnect_task.is_alive()

        forget_finished_reconnect_task(client)

        assert not any(c is client for c in base_client.reconnecting_clients), "死循环残留必须被清除"
        assert client._reconnect_task is None
        assert in_reconnect_loop(client) is False
    finally:
        _clean_registry(client)


@pytest.mark.asyncio
async def test_async_stale_reconnecting_clients_entry_purged_on_forget(monkeypatch: pytest.MonkeyPatch) -> None:
    """async 镜像：真实重连任务因 TypeError 逃出后，``forget_finished_reconnect_task`` 清残留."""
    from socketio import base_client

    client = _make_async_agent()
    try:
        await _die_async_reconnect_loop(client, monkeypatch)
        assert any(c is client for c in base_client.reconnecting_clients), "夹具失效：上游未留下残留条目"
        assert client._reconnect_task is not None and client._reconnect_task.done()

        forget_finished_reconnect_task(client)

        assert not any(c is client for c in base_client.reconnecting_clients), "死循环残留必须被清除"
        assert client._reconnect_task is None
        assert in_reconnect_loop(client) is False
    finally:
        _clean_registry(client)


def test_sync_after_stale_entry_manual_connect_transport_error_surfaces_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    """残留清除后：手工首连的传输族异常（``TimeoutError``，在 allow-list 内）必须原样冒出.

    该探针在「残留未清」的错修下会转红：``_reconnect_task`` 被清而注册表仍含 client ⇒
    ``in_reconnect_loop`` 误判为循环内 ⇒ TimeoutError 被规整为 socketio ``ConnectionError``。
    """
    from socketio import base_client

    client = _make_sync_agent()
    try:
        _die_sync_reconnect_loop(client, monkeypatch)
        forget_finished_reconnect_task(client)

        def _timeout_connect(self: Any, *args: Any, **kwargs: Any) -> None:
            raise TimeoutError("manual dial timed out")

        monkeypatch.setattr(Client, "connect", _timeout_connect)
        with pytest.raises(TimeoutError, match="manual dial timed out"):
            client.connect_to_server("http://localhost:1")
    finally:
        _clean_registry(client)


@pytest.mark.asyncio
async def test_async_after_stale_entry_manual_connect_transport_error_surfaces_raw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """async 镜像：残留清除后手工首连的 TimeoutError 原样冒出。"""
    from socketio import base_client

    client = _make_async_agent()
    try:
        await _die_async_reconnect_loop(client, monkeypatch)
        forget_finished_reconnect_task(client)

        async def _timeout_connect(self: Any, *args: Any, **kwargs: Any) -> None:
            raise TimeoutError("manual dial timed out")

        monkeypatch.setattr(AsyncClient, "connect", _timeout_connect)
        with pytest.raises(TimeoutError, match="manual dial timed out"):
            await client.connect_to_server("http://localhost:1")
    finally:
        _clean_registry(client)


def test_sync_after_stale_entry_4008_maps_to_protocol_version_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """残留清除后：手工首连的 4008 必须仍还原为 ``ProtocolVersionError``（并走 §4 主动断开）.

    该探针在「残留未清」的错修下会转红：误判为循环内 ⇒ ``abort_reconnect_on_version_error`` 返回
    通用 socketio ``ConnectionError``（cause 链不含 body）⇒ 调用方拿不到 ``ProtocolVersionError``。
    """
    from socketio import base_client

    from a2c_smcp.exceptions import ProtocolVersionError

    client = _make_sync_agent()
    try:
        _die_sync_reconnect_loop(client, monkeypatch)
        forget_finished_reconnect_task(client)

        def _4008_connect(self: Any, *args: Any, **kwargs: Any) -> None:
            raise _sio_4008()

        disconnect_calls = {"n": 0}
        original_disconnect = client.disconnect

        def _counting_disconnect() -> None:
            disconnect_calls["n"] += 1
            original_disconnect()

        monkeypatch.setattr(client, "disconnect", _counting_disconnect)
        monkeypatch.setattr(Client, "connect", _4008_connect)
        with pytest.raises(ProtocolVersionError):
            client.connect_to_server("http://localhost:1")
        # 协议 §4 MUST：4008 必须先主动断开一次（不得只抛异常留给底层库自愈）
        assert disconnect_calls["n"] == 1, "4008 路径必须恰好调用一次主动断开"
    finally:
        _clean_registry(client)


@pytest.mark.asyncio
async def test_async_after_stale_entry_4008_maps_to_protocol_version_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """async 镜像：残留清除后手工首连的 4008 仍归 ``ProtocolVersionError``。"""
    from socketio import base_client

    from a2c_smcp.exceptions import ProtocolVersionError

    client = _make_async_agent()
    try:
        await _die_async_reconnect_loop(client, monkeypatch)
        forget_finished_reconnect_task(client)

        async def _4008_connect(self: Any, *args: Any, **kwargs: Any) -> None:
            raise _sio_4008()

        disconnect_calls = {"n": 0}
        original_disconnect = client.disconnect

        async def _counting_disconnect() -> None:
            disconnect_calls["n"] += 1
            await original_disconnect()

        monkeypatch.setattr(client, "disconnect", _counting_disconnect)
        monkeypatch.setattr(AsyncClient, "connect", _4008_connect)
        with pytest.raises(ProtocolVersionError):
            await client.connect_to_server("http://localhost:1")
        # 协议 §4 MUST：4008 必须先主动断开一次（async 镜像）
        assert disconnect_calls["n"] == 1, "4008 路径必须恰好调用一次主动断开"
    finally:
        _clean_registry(client)
