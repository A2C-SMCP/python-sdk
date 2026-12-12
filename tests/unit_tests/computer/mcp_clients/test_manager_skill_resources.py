# -*- coding: utf-8 -*-
# filename: test_manager_skill_resources.py
# @Time    : 2026/05/24
# @Author  : JQQ
# @Email   : jqq1716@gmail.com
# @Software: PyCharm
"""
MCPServerManager.list_skill_resources / read_resource 单元测试（v0.2.1 #59）

测试意图 / Test intentions:
- list_skill_resources：完整消费 cursor 翻页（多页）；仅返回 skill:// + 附 server 归属；非 skill:// 排除
- 某 server 枚举抛错（如未声明 resources 能力）→ 跳过该 server、不阻断其余
- read_resource：委托 client 通用读取；未注册 server → MCPServerNotFoundError
"""

import pytest
from mcp.types import ReadResourceResult, Resource, TextResourceContents

from a2c_smcp.computer.mcp_clients.base_client import (
    MCPCapabilityNotSupportedError,
    MCPServerNotFoundError,
)
from a2c_smcp.computer.mcp_clients.manager import MCPServerManager
from a2c_smcp.computer.mcp_clients.skill_enumeration import SkillEnumerationStatus


class _PagedClient:
    """按 cursor 返回多页 resources/list 的假客户端 / fake client paging resources/list by cursor。"""

    is_session_usable = True

    def __init__(self, pages: list[tuple[list[Resource], str | None]]) -> None:
        self._pages = pages
        self.cursors_seen: list[str | None] = []

    async def list_resources_page(self, cursor: str | None = None) -> tuple[list[Resource], str | None]:
        self.cursors_seen.append(cursor)
        idx = 0 if cursor is None else int(cursor)
        return self._pages[idx]


class _RaisingClient:
    is_session_usable = True

    def __init__(self, exc: BaseException | None = None) -> None:
        self._exc = exc or RuntimeError("enumeration failed")

    async def list_resources_page(self, cursor: str | None = None) -> tuple[list[Resource], str | None]:
        raise self._exc


class _UnusableClient:
    """在册但会话不可用（keepalive 死亡 / 半断开）/ active but unusable."""

    is_session_usable = False

    async def list_resources_page(self, cursor: str | None = None) -> tuple[list[Resource], str | None]:
        raise ConnectionError("not connected")


class _ReadClient:
    def __init__(self, result: ReadResourceResult) -> None:
        self._result = result
        self.read_uris: list[str] = []

    async def get_window_detail(self, uri: str) -> ReadResourceResult:
        self.read_uris.append(str(uri))
        return self._result


def _res(uri: str) -> Resource:
    return Resource(uri=uri, name=uri.rsplit("/", 1)[-1])


async def test_list_skill_resources_exhausts_cursor_and_filters() -> None:
    page0 = ([_res("skill://h/a"), _res("http://h/not-skill"), _res("skill://h/b")], "1")
    page1 = ([_res("skill://h/c")], None)
    client = _PagedClient([page0, page1])
    mgr = MCPServerManager()
    mgr._active_clients = {"srv": client}  # type: ignore[assignment]

    out = await mgr.list_skill_resources()
    names = [str(r.uri) for _, r in out]
    assert names == ["skill://h/a", "skill://h/b", "skill://h/c"]  # 跨页、滤掉 http://
    assert all(s == "srv" for s, _ in out)  # server 归属
    assert client.cursors_seen == [None, "1"]  # 完整消费翻页直至末页


async def test_list_skill_resources_skips_erroring_server() -> None:
    good = _PagedClient([([_res("skill://h/a")], None)])
    bad = _RaisingClient()
    mgr = MCPServerManager()
    mgr._active_clients = {"good": good, "bad": bad}  # type: ignore[assignment]

    out = await mgr.list_skill_resources()
    assert [(s, str(r.uri)) for s, r in out] == [("good", "skill://h/a")]  # bad 被跳过、good 不受影响


async def test_list_skill_resources_server_filter() -> None:
    c1 = _PagedClient([([_res("skill://h/a")], None)])
    c2 = _PagedClient([([_res("skill://h/b")], None)])
    mgr = MCPServerManager()
    mgr._active_clients = {"s1": c1, "s2": c2}  # type: ignore[assignment]

    out = await mgr.list_skill_resources(bundle_id="s2")
    assert [(s, str(r.uri)) for s, r in out] == [("s2", "skill://h/b")]


async def test_read_resource_delegates_and_unknown_server_raises() -> None:
    result = ReadResourceResult(contents=[TextResourceContents(uri="skill://h/a/SKILL.md", text="hi")])
    client = _ReadClient(result)
    mgr = MCPServerManager()
    mgr._active_clients = {"srv": client}  # type: ignore[assignment]

    got = await mgr.read_resource("srv", "skill://h/a/SKILL.md")
    assert got is result
    assert client.read_uris == ["skill://h/a/SKILL.md"]

    with pytest.raises(MCPServerNotFoundError):
        await mgr.read_resource("absent", "skill://h/a/SKILL.md")


# ===========================================================================
# #317 enumerate_skill_resources：按来源的枚举结论
# ===========================================================================
async def test_enumerate_ok_zero_resources_is_authoritative() -> None:
    """OK + 0 条 = 权威空集（对账会**移除**该来源的技能，不是标孤儿）；token 记录 client + generation。"""
    client = _PagedClient([([], None)])
    mgr = MCPServerManager()
    mgr._active_clients = {"empty": client}  # type: ignore[assignment]

    out = await mgr.enumerate_skill_resources()

    assert out.pairs == []
    assert out.sources["empty"].status is SkillEnumerationStatus.OK
    assert out.authoritative == {"empty"}
    assert out.tokens["empty"] == (client, 0)
    assert out.detailed is True


async def test_enumerate_unavailable_client_is_not_authoritative() -> None:
    """在册但会话不可用 → CLIENT_UNAVAILABLE（非权威，保留既有集合）；token 保留供 discovered 对比。"""
    dead = _UnusableClient()
    mgr = MCPServerManager()
    mgr._active_clients = {"dead": dead}  # type: ignore[assignment]

    out = await mgr.enumerate_skill_resources()

    assert out.pairs == []
    assert out.sources["dead"].status is SkillEnumerationStatus.CLIENT_UNAVAILABLE
    assert "dead" not in out.authoritative
    assert out.tokens["dead"] == (dead, 0)


async def test_enumerate_unsupported_capability_is_not_authoritative() -> None:
    """未声明 resources 不是成功列表 → 非权威（不得作为移除/孤儿依据，调用方保留既有 refs）。"""
    client = _RaisingClient(MCPCapabilityNotSupportedError("no resources capability"))
    client.initialize_result = object()  # type: ignore[attr-defined]
    mgr = MCPServerManager()
    mgr._active_clients = {"noskills": client}  # type: ignore[assignment]

    out = await mgr.enumerate_skill_resources()

    assert out.sources["noskills"].status is SkillEnumerationStatus.UNSUPPORTED_CAPABILITY
    assert out.authoritative == set()
    assert out.pairs == []


async def test_enumerate_page_limit_discards_partial_and_keeps_other_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """翻页上限 → 该来源 ENUMERATION_ERROR 且 partial pairs 被丢弃；其他来源不受影响。"""
    monkeypatch.setattr("a2c_smcp.computer.mcp_clients.manager._MAX_SKILL_LIST_PAGES", 1)
    runaway = _PagedClient([([_res("skill://h/a")], "1"), ([_res("skill://h/b")], "2")])
    good = _PagedClient([([_res("skill://g/x")], None)])
    mgr = MCPServerManager()
    mgr._active_clients = {"runaway": runaway, "good": good}  # type: ignore[assignment]

    out = await mgr.enumerate_skill_resources()

    assert [str(r.uri) for _, r in out.pairs] == ["skill://g/x"], "失败来源的 partial pairs 必须丢弃"
    assert out.sources["runaway"].status is SkillEnumerationStatus.ENUMERATION_ERROR
    assert out.sources["good"].status is SkillEnumerationStatus.OK
    assert out.authoritative == {"good"}


async def test_enumerate_source_timeout_is_bounded_and_discards_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单 source 枚举挂死 → 有界返回 ENUMERATION_ERROR（保留既有集合），不拖垮其他来源。"""
    import asyncio

    monkeypatch.setattr("a2c_smcp.computer.mcp_clients.manager._SKILL_LIST_SOURCE_TIMEOUT", 0.05)

    class _HangingClient:
        is_session_usable = True

        async def list_resources_page(self, cursor: str | None = None):
            await asyncio.Event().wait()  # 永不返回

    good = _PagedClient([([_res("skill://g/x")], None)])
    mgr = MCPServerManager()
    mgr._active_clients = {"hang": _HangingClient(), "good": good}  # type: ignore[assignment]

    out = await asyncio.wait_for(mgr.enumerate_skill_resources(), timeout=2)

    assert out.sources["hang"].status is SkillEnumerationStatus.ENUMERATION_ERROR
    assert [str(r.uri) for _, r in out.pairs] == ["skill://g/x"]
    assert out.authoritative == {"good"}


async def test_enumerate_scoped_missing_source_is_unavailable() -> None:
    """scoped 目标不在活跃集（stop/remove 竞态）→ CLIENT_UNAVAILABLE（保留既有集合）。"""
    mgr = MCPServerManager()

    out = await mgr.enumerate_skill_resources("absent")

    assert out.sources["absent"].status is SkillEnumerationStatus.CLIENT_UNAVAILABLE
    assert out.authoritative == set()
