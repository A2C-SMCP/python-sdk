# -*- coding: utf-8 -*-
"""
#316（Computer 镜像）：重连循环内**循环外异常类型**的规整与首连原生透传.

背景：``auth_provider`` 在**建链期**求值，可抛 ``httpx.ConnectError`` / ``aiohttp.ClientError`` / 裸
``OSError``（均非内建 ``ConnectionError`` 子类）。上游重连循环只吞 ``ConnectionError`` / ``ValueError``，
漏网异常会杀死重连任务、``__disconnect_final`` 不触发 ⇒ 入房意图残留。锁定 engineio 4.12.3 下该异常在
处理器内被吞、暂不可达；engineio ≥4.14.0 起处理器异常改重抛（#318），故与 Agent 同构预置兜底。

本文件**直接替换上游 ``AsyncClient.connect``** 抛异常，绕开版本相关的吞/重抛差异，钉住：
- 来自重连循环（``_reconnect_task`` 为当前 task）⇒ 规整为 socketio ``ConnectionError``（循环可吞、有界重试继续）；
- 非重连循环（首连 / 宿主手工连接）⇒ 原异常**原生透传**（不得被静默规整）。
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest
from socketio.exceptions import ConnectionError as SioConnectionError

import a2c_smcp.computer.socketio.client as client_mod
from a2c_smcp.computer.computer import Computer
from a2c_smcp.computer.socketio.client import SMCPComputerClient

_URL = "http://localhost:1"


async def _provider() -> dict[str, str]:
    return {"token": "t"}


async def _materialize_noop() -> None:
    """跳过持久化身份物化（本用例只测异常规整）。实例属性调用不带 self。"""


@pytest.fixture
def client() -> SMCPComputerClient:
    return SMCPComputerClient(computer=MagicMock(spec=Computer), reconnection=True)


@pytest.mark.asyncio
async def test_in_reconnect_loop_foreign_exception_is_normalized(
    client: SMCPComputerClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重连尝试中上游抛裸 OSError ⇒ 规整为 socketio ConnectionError（循环可吞、继续有界重试）。"""

    async def _boom(self: Any, *args: Any, **kwargs: Any) -> None:
        raise OSError("provider transport down")

    monkeypatch.setattr(client_mod.AsyncClient, "connect", _boom)
    monkeypatch.setattr(client, "_amaterialize_computer_id", _materialize_noop, raising=False)
    client._reconnect_task = asyncio.current_task()

    with pytest.raises(SioConnectionError):
        await client.connect(_URL, auth_provider=_provider)


@pytest.mark.asyncio
async def test_outside_reconnect_loop_foreign_exception_propagates_raw(
    client: SMCPComputerClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非重连循环（首连 / 宿主手工连接）⇒ 原异常透传，不得被静默规整。"""

    async def _boom(self: Any, *args: Any, **kwargs: Any) -> None:
        raise OSError("provider transport down")

    monkeypatch.setattr(client_mod.AsyncClient, "connect", _boom)
    monkeypatch.setattr(client, "_amaterialize_computer_id", _materialize_noop, raising=False)
    client._reconnect_task = None

    with pytest.raises(OSError, match="provider transport down"):
        await client.connect(_URL, auth_provider=_provider)
