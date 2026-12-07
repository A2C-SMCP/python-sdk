# -*- coding: utf-8 -*-
# filename: test_manager_skill_lifecycle.py
# @Time    : 2026/12/07
# @Author  : JQQ
# @Email   : jqq1716@gmail.com
# @Software: PyCharm
"""
#317：MCPServerManager client 生命周期回调 / start-on-dead / stop epoch 单元测试。

覆盖 / Coverage:
- started 在 commit 登记同步段内恰好一次；被拒 commit 不发；
- state callback（error/disconnected）→ unavailable；
- stopped 在 adisconnect **之前**发（断开抛错也不丢）；
- stop 后 late commit（detached OAuth 形态）被 stop epoch 拒绝，不复活来源；
- 在册但不可用的 client：astart 不再假成功，出册后重新 spawn 并再次 started。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp import StdioServerParameters

import a2c_smcp.computer.mcp_clients.manager as manager_mod
from a2c_smcp.computer.mcp_clients.manager import MCPServerManager
from a2c_smcp.computer.mcp_clients.model import StdioServerConfig


class _FakeClient:
    """满足 manager 提交/刷新最小面的假 client。"""

    def __init__(self, *, usable: bool = True) -> None:
        self.state = "connected"
        self.is_session_usable = usable
        self.aconnect = AsyncMock()
        self.adisconnect = AsyncMock()
        self.list_tools = AsyncMock(return_value=[])
        self.call_tool = AsyncMock()
        self.log_label: str | None = None


def _config(name: str) -> StdioServerConfig:
    return StdioServerConfig(name=name, server_parameters=MagicMock(spec=StdioServerParameters))


@pytest.fixture
def events() -> list[tuple[str, str]]:
    return []


@pytest.fixture
def manager(events: list[tuple[str, str]]) -> MCPServerManager:
    return MCPServerManager(
        auto_connect=False,
        client_lifecycle_callback=lambda bid, ev: events.append((bid, ev)),
    )


def _install_factory(monkeypatch: pytest.MonkeyPatch, clients: list[_FakeClient]) -> dict[str, Any]:
    """按调用序返回 clients；记录传入的 state_change_callback。"""
    recorded: dict[str, Any] = {"calls": 0, "callbacks": []}
    queue = list(clients)

    def factory(config: Any, message_handler: Any = None, state_change_callback: Any = None, **_kw: Any) -> _FakeClient:
        recorded["calls"] += 1
        recorded["callbacks"].append(state_change_callback)
        if queue:
            return queue.pop(0)
        return _FakeClient()

    monkeypatch.setattr(manager_mod, "client_factory", factory)
    return recorded


@pytest.mark.asyncio
async def test_started_emitted_once_after_commit(
    manager: MCPServerManager, events: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = _install_factory(monkeypatch, [_FakeClient()])
    await manager.ainitialize([_config("srv")])

    await manager.astart_client("srv")

    assert events == [("srv", "started")]
    assert recorded["calls"] == 1
    assert callable(recorded["callbacks"][0]), "manager 必须给 client 装状态回调"


@pytest.mark.asyncio
async def test_state_callback_error_and_disconnected_emit_unavailable(
    manager: MCPServerManager, events: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = _install_factory(monkeypatch, [_FakeClient()])
    await manager.ainitialize([_config("srv")])
    await manager.astart_client("srv")
    events.clear()
    cb = recorded["callbacks"][0]

    cb("connected", "error")
    cb("error", "disconnected")

    assert events == [("srv", "unavailable"), ("srv", "unavailable")]


@pytest.mark.asyncio
async def test_stopped_emitted_before_disconnect_even_if_disconnect_raises(
    manager: MCPServerManager, events: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _FakeClient()
    _install_factory(monkeypatch, [client])
    await manager.ainitialize([_config("srv")])
    await manager.astart_client("srv")
    events.clear()
    client.adisconnect = AsyncMock(side_effect=RuntimeError("boom"))

    with pytest.raises(RuntimeError):
        await manager.astop_client("srv")

    assert events == [("srv", "stopped")], "断开抛错不得丢失 stopped"
    assert "srv" not in manager._active_clients


@pytest.mark.asyncio
async def test_late_commit_after_stop_is_rejected_by_stop_epoch(
    manager: MCPServerManager, events: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_factory(monkeypatch, [_FakeClient(), _FakeClient()])
    cfg = _config("srv")
    await manager.ainitialize([cfg])
    await manager.astart_client("srv")
    await manager.astop_client("srv")
    events.clear()

    stale = _FakeClient()
    await manager._commit_active_client("srv", stale, 0, config=cfg, stop_epoch=0)

    assert "srv" not in manager._active_clients, "stop 后的 late commit 不得复活来源"
    assert events == [], "被拒 commit 不发 started"
    stale.adisconnect.assert_awaited()  # 被拒 client 必须显式回收


@pytest.mark.asyncio
async def test_commit_with_current_stop_epoch_succeeds(
    manager: MCPServerManager, events: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_factory(monkeypatch, [_FakeClient()])
    cfg = _config("srv")
    await manager.ainitialize([cfg])
    await manager.astop_client("srv")  # 即使无活跃 client 也 bump epoch
    events.clear()
    current = manager._stop_epochs.get("srv", 0)

    fresh = _FakeClient()
    await manager._commit_active_client("srv", fresh, 0, config=cfg, stop_epoch=current)

    assert manager._active_clients["srv"] is fresh
    assert events == [("srv", "started")]


@pytest.mark.asyncio
async def test_astart_after_keepalive_death_reconnects_instead_of_false_ok(
    manager: MCPServerManager, events: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _FakeClient()
    _install_factory(monkeypatch, [dead, _FakeClient()])
    await manager.ainitialize([_config("srv")])
    await manager.astart_client("srv")
    events.clear()

    # keepalive 死亡：仍在 _active_clients，但会话不可用
    dead.is_session_usable = False
    dead.state = "error"

    await manager.astart_client("srv")

    assert dead.adisconnect.await_count == 1, "死 client 必须被出册并回收"
    assert "srv" in manager._active_clients
    assert manager._active_clients["srv"] is not dead
    # 丢弃死 client 时兜底发一次幂等 UNAVAILABLE（标孤儿），重连成功再发 started（恢复触发点）
    assert ("srv", "unavailable") in events
    assert events[-1] == ("srv", "started"), "重连成功必须重新发 started（技能恢复的触发点）"


@pytest.mark.asyncio
async def test_astart_after_dead_handshake_failure_does_not_emit_started(
    manager: MCPServerManager, events: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _FakeClient()
    new = _FakeClient()
    new.aconnect = AsyncMock(side_effect=ConnectionError("handshake failed"))
    _install_factory(monkeypatch, [dead, new])
    await manager.ainitialize([_config("srv")])
    await manager.astart_client("srv")
    events.clear()

    dead.is_session_usable = False
    with pytest.raises(ConnectionError):
        await manager.astart_client("srv")

    assert ("srv", "unavailable") in events, "丢弃死 client 必须兜底标孤儿"
    assert all(ev != "started" for _, ev in events), "连接失败不得发 started"
