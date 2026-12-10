# -*- coding: utf-8 -*-
"""
#316：``connect_to_server`` 向 socketio 传 **provider bound method**（而非一次性求值的静态 dict）。

契约（架构师派单 + 预检订正）：
- ``auth`` / ``headers`` 都是 callable，由 python-socketio 在**每次建链 / connect 尝试时**求值；
- ``**kwargs`` 末尾保持覆盖优先：调用方显式传 ``auth=`` / ``headers=`` 时**不**走 provider
  （``connect_to_server`` 不再急切调用 provider —— 行为变化，由本文件钉住）；
- ``auth=None`` 原样传给 socketio；
- **循环外**（首连 / 宿主手工连接）的异常原样透传（不包装）；重连循环内的规整见
  `tests/integration_tests/agent/test_agent_auth_refresh_reconnect.py`。auth 异常在上游 engineio
  处理器内的可见性随版本不同（v0.5.2 起依赖下限 engineio>=4.14 / socketio>=5.17，异常以
  `Connect handler failed: ...` 可见；更旧上游会吞掉且消息为空），本文件不断言该层。

真实重连闭环（强校验 token 的服务端）见
``tests/integration_tests/agent/test_agent_auth_refresh_reconnect.py``；本文件只钉参数形态。
"""

from __future__ import annotations

from typing import Any

import pytest

from a2c_smcp.agent.auth import DefaultAgentAuthProvider
from a2c_smcp.agent.client import AsyncSMCPAgentClient
from a2c_smcp.agent.sync_client import SMCPAgentClient

_URL = "http://localhost:1"


class _CountingAuth(DefaultAgentAuthProvider):
    """可轮换 token 且分别统计 auth / headers 调用次数的 provider。"""

    def __init__(self) -> None:
        super().__init__(agent_id="agent-1", office_id="office-1")
        self.token = "token-A"
        self.route = "r1"
        self.auth_calls = 0
        self.header_calls = 0

    def get_connection_auth(self) -> dict[str, Any] | None:
        self.auth_calls += 1
        return {"token": self.token}

    def get_connection_headers(self) -> dict[str, str]:
        self.header_calls += 1
        return {"X-Route": self.route}


def _capture_sync(monkeypatch: pytest.MonkeyPatch, agent: SMCPAgentClient) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def _fake_connect(url: str, **kwargs: Any) -> None:
        captured.update(kwargs)
        captured["_url"] = url

    monkeypatch.setattr(agent, "connect", _fake_connect)
    return captured


def _capture_async(monkeypatch: pytest.MonkeyPatch, agent: AsyncSMCPAgentClient) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def _fake_connect(url: str, **kwargs: Any) -> None:
        captured.update(kwargs)
        captured["_url"] = url

    monkeypatch.setattr(agent, "connect", _fake_connect)
    return captured


def test_sync_connect_passes_callables_refreshing_current_values(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _CountingAuth()
    agent = SMCPAgentClient(auth_provider=provider)
    captured = _capture_sync(monkeypatch, agent)

    agent.connect_to_server(_URL)

    assert callable(captured["auth"]) and callable(captured["headers"])
    assert captured["auth"]() == {"token": "token-A"}
    assert captured["headers"]() == {"X-Route": "r1"}

    # provider 轮换后，同一对 callable 返回**当前**值（socketio 每次尝试都会重新调用）
    provider.token = "token-B"
    provider.route = "r2"
    assert captured["auth"]() == {"token": "token-B"}
    assert captured["headers"]() == {"X-Route": "r2"}


@pytest.mark.asyncio
async def test_async_connect_passes_callables_refreshing_current_values(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _CountingAuth()
    agent = AsyncSMCPAgentClient(auth_provider=provider)
    captured = _capture_async(monkeypatch, agent)

    await agent.connect_to_server(_URL)

    assert callable(captured["auth"]) and callable(captured["headers"])
    assert captured["auth"]() == {"token": "token-A"}

    provider.token = "token-B"
    assert captured["auth"]() == {"token": "token-B"}


def test_sync_explicit_kwargs_override_and_skip_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """显式 ``auth=`` / ``headers=`` 覆盖 bound method，且 ``connect_to_server`` 不再急切调用 provider。"""
    provider = _CountingAuth()
    agent = SMCPAgentClient(auth_provider=provider)
    captured = _capture_sync(monkeypatch, agent)

    explicit_auth = {"token": "manual"}
    explicit_headers = {"X-Route": "manual"}
    agent.connect_to_server(_URL, auth=explicit_auth, headers=explicit_headers)

    assert captured["auth"] is explicit_auth
    assert captured["headers"] is explicit_headers
    assert provider.auth_calls == 0, "显式覆盖时 connect_to_server 不得急切求值 provider（#316 行为变化）"
    assert provider.header_calls == 0


@pytest.mark.asyncio
async def test_async_explicit_auth_none_is_passed_through(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _CountingAuth()
    agent = AsyncSMCPAgentClient(auth_provider=provider)
    captured = _capture_async(monkeypatch, agent)

    await agent.connect_to_server(_URL, auth=None)

    assert captured["auth"] is None


class _Boom(RuntimeError):
    """provider 自有异常类型（非 socketio / 非内建 ConnectionError）。"""


class _BoomAuth(_CountingAuth):
    def get_connection_auth(self) -> dict[str, Any] | None:
        raise _Boom("signer unavailable")


def test_sync_first_connect_provider_exception_not_wrapped_by_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """**首连**路径 provider 异常：SDK **不包装**（本用例钉 SDK 层；求值发生在 connect 期）。

    真实 wire 下 engineio 会把处理器异常包装为 ``ConnectionError('Connect handler failed: ...')``
    （v0.5.2 依赖下限 engineio>=4.14 / socketio>=5.17，由真实 wire 用例覆盖）；此处用「会真实求值
    auth 的 connect 替身」验证 SDK 只把 bound method 交给 socketio、不急切调用、不包装异常。
    """
    provider = _BoomAuth()
    agent = SMCPAgentClient(auth_provider=provider)
    reached = {"connect": 0}

    def _fake_connect(url: str, **kwargs: Any) -> None:
        reached["connect"] += 1
        kwargs["auth"]()  # 模拟 socketio 在连接期对 callable 求值

    monkeypatch.setattr(agent, "connect", _fake_connect)

    with pytest.raises(_Boom, match="signer unavailable"):
        agent.connect_to_server(_URL)
    assert reached["connect"] == 1, "求值必须发生在 connect 期（而非 connect_to_server 急切调用）"


@pytest.mark.asyncio
async def test_async_first_connect_provider_exception_not_wrapped_by_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """async 镜像：首连 provider 异常 SDK 不包装（真实 wire 由 engineio 包装，见同步用例说明）。"""
    provider = _BoomAuth()
    agent = AsyncSMCPAgentClient(auth_provider=provider)
    reached = {"connect": 0}

    async def _fake_connect(url: str, **kwargs: Any) -> None:
        reached["connect"] += 1
        kwargs["auth"]()

    monkeypatch.setattr(agent, "connect", _fake_connect)

    with pytest.raises(_Boom, match="signer unavailable"):
        await agent.connect_to_server(_URL)
    assert reached["connect"] == 1


@pytest.mark.parametrize("client_kind", ["sync", "async"])
def test_foreign_exception_outside_reconnect_loop_propagates_raw(
    monkeypatch: pytest.MonkeyPatch, client_kind: str,
) -> None:
    """**非重连循环**（首连 / 宿主手工连接）的循环外异常必须原生透传——不得被规整成 ConnectionError.

    裸 ``OSError`` 钉 catch-all（``if loop_error is None: raise``）分支；headers 首连异常走此路径。
    auth 的首连异常经上游 engineio 处理器——v0.5.2 下限起包装为
    ``ConnectionError('Connect handler failed: ...')``，由真实 wire 用例覆盖，不走本分支。
    """

    import a2c_smcp.agent.client as async_mod
    import a2c_smcp.agent.sync_client as sync_mod

    if client_kind == "sync":

        def _boom(self: Any, *args: Any, **kwargs: Any) -> None:
            raise OSError("non-loop foreign error")

        monkeypatch.setattr(sync_mod.Client, "connect", _boom)
        agent_s = sync_mod.SMCPAgentClient(auth_provider=_CountingAuth())
        with pytest.raises(OSError, match="non-loop foreign error"):
            agent_s.connect_to_server(_URL)
    else:

        async def _aboom(self: Any, *args: Any, **kwargs: Any) -> None:
            raise OSError("non-loop foreign error")

        monkeypatch.setattr(async_mod.AsyncClient, "connect", _aboom)

        async def _run() -> None:
            agent_a = async_mod.AsyncSMCPAgentClient(auth_provider=_CountingAuth())
            with pytest.raises(OSError, match="non-loop foreign error"):
                await agent_a.connect_to_server(_URL)

        import asyncio

        asyncio.run(_run())
