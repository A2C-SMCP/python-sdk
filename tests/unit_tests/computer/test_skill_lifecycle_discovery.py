# -*- coding: utf-8 -*-
# filename: test_skill_lifecycle_discovery.py
# @Time    : 2026/12/07
# @Author  : JQQ
# @Email   : jqq1716@gmail.com
# @Software: PyCharm
"""
#317（A）MCP 源 SKILL 生命周期发现的单元测试。

覆盖 / Coverage:
- ``started``（连接/start/restart 提交）→ 单飞 scoped 发现 + registry 更新后通知；
- ``stopped`` / ``unavailable`` → 按精确 source 标孤儿（并发可用替代 client 时不误标）；
- ``ENUMERATION_ERROR`` 保留既有活跃集合；``UNSUPPORTED_CAPABILITY`` 权威空集 → 孤儿；
- scoped restage 只对账该 source；``failed_uris`` 对应的既有 ref 保留；
- 代际守卫（失配整源丢弃）；单飞合并；惰性 get_skills（有界/覆盖零开销）；
- 停机闸断；多 Computer 隔离。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import Resource, ResourceListChangedNotification

from a2c_smcp.computer.computer import Computer
from a2c_smcp.computer.mcp_clients.skill_enumeration import (
    SkillEnumerationStatus,
    SkillResourceEnumeration,
    SkillSourceEnumeration,
)

_SKILL_MD = "---\nname: demo\ndescription: demo skill\n---\n# demo\n"


# ── doubles ─────────────────────────────────────────────────────────────────
class _DetailedManager:
    """最小详细 manager：enumerate / tokens / usability / aclose。"""

    def __init__(self) -> None:
        self.enumerate_calls: list[str | None] = []
        self.full_listing: SkillResourceEnumeration = _listing([])
        self.scoped_listings: dict[str, SkillResourceEnumeration] = {}
        self.tokens: dict[str, tuple[object, int]] = {}
        self.usable: set[str] = set()
        self.closed = False

    def set_source(
        self,
        bundle_id: str,
        *,
        pairs: list[tuple[str, Resource]] | None = None,
        status: SkillEnumerationStatus = SkillEnumerationStatus.OK,
        token: tuple[object, int] | None = None,
        usable: bool = True,
    ) -> None:
        pairs = pairs or []
        listing = _listing(pairs, statuses={bundle_id: status}, tokens={} if token is None else {bundle_id: token})
        self.scoped_listings[bundle_id] = listing
        # full listing = 合并所有 source 的当前 scoped 状态
        merged_pairs: list[tuple[str, Resource]] = []
        merged_sources: dict[str, SkillSourceEnumeration] = {}
        merged_tokens: dict[str, tuple[object, int]] = {}
        for _bid, one in self.scoped_listings.items():
            merged_pairs.extend(one.pairs)
            merged_sources.update(one.sources)
            merged_tokens.update(one.tokens)
        self.full_listing = SkillResourceEnumeration(
            pairs=merged_pairs, sources=merged_sources, tokens=merged_tokens, detailed=True
        )
        if token is not None:
            self.tokens[bundle_id] = token
        if usable:
            self.usable.add(bundle_id)
        else:
            self.usable.discard(bundle_id)

    async def enumerate_skill_resources(self, bundle_id: str | None = None) -> SkillResourceEnumeration:
        self.enumerate_calls.append(bundle_id)
        if bundle_id is None:
            return self.full_listing
        if bundle_id in self.scoped_listings:
            return self.scoped_listings[bundle_id]
        return _listing([], statuses={bundle_id: SkillEnumerationStatus.CLIENT_UNAVAILABLE})

    async def list_skill_resources(self, bundle_id: str | None = None) -> list[tuple[str, Resource]]:
        """旧式回退面：供变异 M2「重引 source-blind union 短路」可运行（正常路径走 enumerate）。"""
        pairs = self.full_listing.pairs
        if bundle_id is None:
            return list(pairs)
        return [(bid, res) for bid, res in pairs if bid == bundle_id]

    async def list_windows(self) -> list[tuple[str, Resource]]:
        """资源刷新一轮会先跑 window 路径；无窗口资源。"""
        return []

    def active_skill_source_tokens(self) -> dict[str, tuple[object, int]]:
        return {bid: tok for bid, tok in self.tokens.items() if bid in self.usable}

    def has_usable_client(self, bundle_id: str) -> bool:
        return bundle_id in self.usable

    def skill_source_token(self, bundle_id: str) -> tuple[object, int] | None:
        return self.tokens.get(bundle_id) if bundle_id in self.usable else None

    async def aclose(self) -> None:
        self.closed = True


def _listing(
    pairs: list[tuple[str, Resource]],
    *,
    statuses: dict[str, SkillEnumerationStatus] | None = None,
    tokens: dict[str, tuple[object, int]] | None = None,
) -> SkillResourceEnumeration:
    sources: dict[str, SkillSourceEnumeration] = {}
    for bid, status in (statuses or {}).items():
        sources[bid] = SkillSourceEnumeration(status)
    for bid, _ in pairs:
        sources.setdefault(bid, SkillSourceEnumeration(SkillEnumerationStatus.OK))
    return SkillResourceEnumeration(
        pairs=list(pairs), sources=sources, tokens=dict(tokens or {}), detailed=True
    )


def _mounted(uri: str, src: Path) -> Resource:
    src.mkdir(parents=True, exist_ok=True)
    (src / "SKILL.md").write_text(_SKILL_MD, encoding="utf-8")
    return Resource(uri=uri, name=uri.rsplit("/", 1)[-1], _meta={"source": "mounted", "mount_dir": str(src)})


def _computer(tmp_path: Path) -> Computer:
    comp = Computer(name="comp-317", skill_home=tmp_path / "home", auto_connect=False, auto_reconnect=False)
    assert comp.skill_home == (tmp_path / "home").resolve(), "公共路径解析 SKILL Home"
    return comp


async def _settle(comp: Computer) -> None:
    while True:
        task = comp._skill_refresh_task
        if task is None or task.done():
            return
        await task


def _spy_notify(comp: Computer, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []

    def spy() -> None:
        calls.append(comp.skill_registry.revision)

    monkeypatch.setattr(comp._skill_debouncer, "mark_dirty", spy)
    return calls


# ── started → 发现 ─────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_started_triggers_scoped_discovery_and_notifies_after_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    token = (object(), 1)
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    notified = _spy_notify(comp, monkeypatch)

    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)

    assert mgr.enumerate_calls == ["a"], "started 应做 scoped 枚举"
    assert [s["name"] for s in comp.get_skills()] == ["mcp:a:demo"]
    assert comp._skill_discovered_tokens["a"] == token
    assert notified and notified[0] > 0, "通知必须在 registry 真实更新之后"


@pytest.mark.asyncio
async def test_eager_start_notifies_even_without_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """skill.md §5：连接后 eager 成功枚举 MUST 发 server:update_skills（即使集合未变）。"""
    comp = _computer(tmp_path)
    # eager 通知仅在册（有 Socket.IO 客户端/Agent 可收）时登记；weakref 需保持强引用。
    dummy_client = type("_DummyClient", (), {})()
    comp.socketio_client = dummy_client  # type: ignore[assignment]
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    notified = _spy_notify(comp, monkeypatch)

    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)
    first_revision = comp.skill_registry.revision
    notified.clear()

    # 同内容、新 client（重连）→ registry 无变化，但 eager 首装仍须通知
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 2))
    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)

    assert dummy_client is not None  # weakref 强引用保持到断言之后
    assert comp.skill_registry.revision == first_revision
    assert notified, "eager 成功枚举即使集合未变也必须发 update_skills"


@pytest.mark.asyncio
async def test_restage_entry_notifies_on_eager_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """🟡3（#323 隔离度强化）：集合无变化、**仅** eager force 时也必须通知。"""
    comp = _computer(tmp_path)
    dummy_client = type("_DummyClient", (), {})()
    comp.socketio_client = dummy_client  # type: ignore[assignment]
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]

    # 先建基线：注册本身会推进 revision——旧写法「首轮注册 + force」会因真实变化而绿，未隔离 force。
    await comp._restage_mcp_skills()
    revision = comp.skill_registry.revision
    notified = _spy_notify(comp, monkeypatch)
    comp._skill_force_notify.add("a")

    await comp._restage_mcp_skills()

    assert dummy_client is not None
    assert comp.skill_registry.revision == revision, "集合无变化——通知不得来自真实变化"
    assert notified, "仅 eager force 在 _restage 入口也必须触发通知"


@pytest.mark.asyncio
async def test_eager_start_without_client_does_not_force_notify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无 Socket.IO 客户端（纯本地 CLI）时 eager 成功不登记强制通知，避免扰动交互式 prompt。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    notified = _spy_notify(comp, monkeypatch)

    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)
    revision = comp.skill_registry.revision
    notified.clear()

    mgr.set_source("a", pairs=[("a", res)], token=(object(), 2))
    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)

    assert comp.skill_registry.revision == revision
    assert notified == [], "无客户端时不应为『通知无人可收』的 eager 轮次扰动 debouncer"


# ── stopped / unavailable → 孤儿 ───────────────────────────────────────────
@pytest.mark.asyncio
async def test_stopped_orphans_exact_source_and_notifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    notified = _spy_notify(comp, monkeypatch)

    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)
    notified.clear()

    mgr.usable.discard("a")
    comp._on_mcp_client_lifecycle("a", "stopped")

    assert comp.get_skills() == []
    assert comp.skill_registry.is_orphan("mcp:a:demo")
    assert notified, "孤儿翻转后必须通知"


@pytest.mark.asyncio
async def test_unavailable_does_not_orphan_when_replacement_client_is_usable(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)

    # 新 client 已提交且可用：旧 client 的退役/失败事件不得误标健康来源
    comp._on_mcp_client_lifecycle("a", "unavailable")

    assert [s["name"] for s in comp.get_skills()] == ["mcp:a:demo"]


# ── 枚举失败 / 能力缺失 ────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_enumeration_error_preserves_active_set(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)
    assert comp.skill_registry.resolve("mcp:a:demo") is not None

    # 同一 client 的枚举瞬时失败 → 不得当权威空集批量孤儿
    mgr.set_source("a", pairs=[], status=SkillEnumerationStatus.ENUMERATION_ERROR, token=(object(), 1))
    await comp._restage_mcp_skills()

    assert comp.skill_registry.resolve("mcp:a:demo") is not None, "失败来源必须保留既有活跃集合"


@pytest.mark.asyncio
async def test_unsupported_capability_retains_existing_refs(tmp_path: Path) -> None:
    """能力缺失不是成功列表 → 保留既有 refs（不移除、不孤儿）。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)

    mgr.set_source(
        "a", pairs=[], status=SkillEnumerationStatus.UNSUPPORTED_CAPABILITY, token=(object(), 1)
    )
    await comp._restage_mcp_skills()

    assert comp.skill_registry.resolve("mcp:a:demo") is not None, "能力缺失不得移除/孤儿"


@pytest.mark.asyncio
async def test_client_unavailable_with_same_discovered_token_orphans(tmp_path: Path) -> None:
    """兜底：同一 client 已死但状态回调缺失（收敛放弃）→ 刷新轮按 discovered token 匹配标孤儿。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    token = (object(), 1)
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)
    assert comp._skill_discovered_tokens["a"] == token

    mgr.usable.discard("a")
    mgr.set_source("a", pairs=[], status=SkillEnumerationStatus.CLIENT_UNAVAILABLE, token=token, usable=False)
    await comp._restage_mcp_skills()

    assert comp.skill_registry.is_orphan("mcp:a:demo")


@pytest.mark.asyncio
async def test_client_unavailable_with_different_token_keeps_existing(tmp_path: Path) -> None:
    """已换代（token 不同）的不可用来源 → 保留既有集合，交给对应生命周期事件处理。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)

    mgr.set_source(
        "a",
        pairs=[],
        status=SkillEnumerationStatus.CLIENT_UNAVAILABLE,
        token=(object(), 2),
        usable=False,
    )
    await comp._restage_mcp_skills()

    assert comp.skill_registry.resolve("mcp:a:demo") is not None


# ── scoped 对账 / failed_uris 保留 ─────────────────────────────────────────
@pytest.mark.asyncio
async def test_scoped_restage_reconciles_only_that_source(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res_a = _mounted("skill://a/demo", tmp_path / "src-a")
    res_b = _mounted("skill://b/demo", tmp_path / "src-b")
    mgr.set_source("a", pairs=[("a", res_a)], token=(object(), 1))
    mgr.set_source("b", pairs=[("b", res_b)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()
    assert {s["name"] for s in comp.get_skills()} == {"mcp:a:demo", "mcp:b:demo"}

    # 仅 a 的成功全量列表缺席（b 未参与本轮）→ 只**移除** a 的技能（不是孤儿）
    mgr.set_source("a", pairs=[], token=(object(), 1))
    await comp._restage_mcp_skills("a")

    assert "mcp:a:demo" not in comp.skill_registry, "成功列表缺席 → unregister（移除）"
    assert not comp.skill_registry.is_orphan("mcp:a:demo")
    assert comp.skill_registry.resolve("mcp:b:demo") is not None


@pytest.mark.asyncio
async def test_failed_uri_keeps_existing_ref_active(tmp_path: Path) -> None:
    """source 枚举 OK 但单技能物化失败 → 该 URI 的既有 active ref 保留（不误孤儿）。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    src = tmp_path / "src-a"
    res = _mounted("skill://a/demo", src)
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()
    assert comp.skill_registry.resolve("mcp:a:demo") is not None

    import shutil

    shutil.rmtree(src)  # 物化源消失 → failed_uris
    await comp._restage_mcp_skills()

    assert comp.skill_registry.resolve("mcp:a:demo") is not None, "失败 URI 的旧包仍在 → 不得孤儿"


# ── 代际守卫 / 单飞 / 惰性 ─────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_generation_mismatch_discards_staging_results(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    old_token = (object(), 1)
    mgr.set_source("a", pairs=[("a", res)], token=old_token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    # 枚举快照仍是旧 token，但 manager 当前 token 已换代 → guard 失配
    mgr.tokens["a"] = (object(), 2)

    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)

    assert comp.get_skills() == [], "失配代际不得注册"
    assert "a" not in comp._skill_discovered_tokens


@pytest.mark.asyncio
async def test_single_flight_coalesces_started_events(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res_a = _mounted("skill://a/demo", tmp_path / "src-a")
    res_b = _mounted("skill://b/demo", tmp_path / "src-b")
    mgr.set_source("a", pairs=[("a", res_a)], token=(object(), 1))
    mgr.set_source("b", pairs=[("b", res_b)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]

    comp._on_mcp_client_lifecycle("a", "started")
    comp._on_mcp_client_lifecycle("b", "started")
    await _settle(comp)

    # 两个 scoped 事件在同一同步段合并 → 一轮全量；不得逐事件各跑一轮
    assert len(mgr.enumerate_calls) == 1
    assert {s["name"] for s in comp.get_skills()} == {"mcp:a:demo", "mcp:b:demo"}


@pytest.mark.asyncio
async def test_lazy_discovery_triggers_once_then_zero_overhead(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]

    await comp.aensure_skills_discovered(timeout=1)
    assert [s["name"] for s in comp.get_skills()] == ["mcp:a:demo"]
    calls = len(mgr.enumerate_calls)

    await comp.aensure_skills_discovered(timeout=1)
    assert len(mgr.enumerate_calls) == calls, "已覆盖 → 零枚举开销"


@pytest.mark.asyncio
async def test_lazy_discovery_timeout_returns_without_raising(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    token = (object(), 1)
    listing = _listing([("a", _mounted("skill://a/demo", tmp_path / "src-a"))], tokens={"a": token})

    class _SlowManager(_DetailedManager):
        async def enumerate_skill_resources(self, bundle_id: str | None = None) -> SkillResourceEnumeration:
            self.enumerate_calls.append(bundle_id)
            started.set()
            await release.wait()
            return listing

    mgr = _SlowManager()
    mgr.set_source("a", pairs=[], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]

    await asyncio.wait_for(comp.aensure_skills_discovered(timeout=0.05), timeout=2)
    assert started.is_set()
    assert comp.get_skills() == [], "超时应返回当前 registry（尚未注册）"

    release.set()
    await _settle(comp)
    assert [s["name"] for s in comp.get_skills()] == ["mcp:a:demo"], "shield 保留的在途轮次应完成并生效"


# ── 停机闸断 / 多 Computer ─────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_shutdown_stops_scheduling_and_notifications(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    mgr.set_source("a", pairs=[], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    notified = _spy_notify(comp, monkeypatch)

    await comp.shutdown()
    assert comp._skill_refresh_stopped is True
    assert mgr.closed is True

    comp._on_mcp_client_lifecycle("a", "started")
    assert comp._skill_refresh_task is None
    assert notified == []


@pytest.mark.asyncio
async def test_attach_mcp_manager_unbinds_previous_and_resolves_home(tmp_path: Path) -> None:
    """attach：解绑旧 manager 的 lifecycle callback + 未解析 SKILL Home 时按公共路径解析。"""

    class _ManagerStub:
        def __init__(self) -> None:
            self.callback: object = "unset"

        def set_client_lifecycle_callback(self, cb: object) -> None:
            self.callback = cb

        def has_usable_client(self, bundle_id: str) -> bool:
            return False

    comp = Computer(
        name="comp-attach", skill_home=tmp_path / "home", auto_connect=False, auto_reconnect=False
    )
    assert comp._skill_home is None
    m1, m2 = _ManagerStub(), _ManagerStub()

    comp.attach_mcp_manager(m1)  # type: ignore[arg-type]
    assert comp._skill_home == (tmp_path / "home").resolve(), "attach 应解析 SKILL Home"
    assert callable(m1.callback)

    comp.attach_mcp_manager(m2)  # type: ignore[arg-type]
    assert m1.callback is None, "旧 manager 的 lifecycle callback 应被解绑"
    assert callable(m2.callback)


@pytest.mark.asyncio
async def test_multi_computer_isolation(tmp_path: Path) -> None:
    comp_a = _computer(tmp_path / "ca")
    comp_b = _computer(tmp_path / "cb")
    mgr_a = _DetailedManager()
    mgr_b = _DetailedManager()
    res_a = _mounted("skill://srv/demo", tmp_path / "src-a")
    res_b = _mounted("skill://srv/demo", tmp_path / "src-b")
    mgr_a.set_source("srv", pairs=[("srv", res_a)], token=(object(), 1))
    mgr_b.set_source("srv", pairs=[("srv", res_b)], token=(object(), 1))
    comp_a.mcp_manager = mgr_a  # type: ignore[assignment]
    comp_b.mcp_manager = mgr_b  # type: ignore[assignment]

    comp_a._on_mcp_client_lifecycle("srv", "started")
    comp_b._on_mcp_client_lifecycle("srv", "started")
    await _settle(comp_a)
    await _settle(comp_b)
    assert comp_a.get_skills() and comp_b.get_skills()

    mgr_a.usable.discard("srv")
    comp_a._on_mcp_client_lifecycle("srv", "stopped")

    assert comp_a.get_skills() == []
    assert [s["name"] for s in comp_b.get_skills()] == ["mcp:srv:demo"], "A 的 stop 不得影响 B"


# ── get_skills 惰性触发边界 ────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_on_get_skills_validates_computer_before_discovery(tmp_path: Path) -> None:
    """畸形请求（computer 不匹配）不得触发全量 RPC。"""
    from a2c_smcp.computer.socketio.client import SMCPComputerClient
    from a2c_smcp.exceptions import SMCPNamespaceError

    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    comp.mcp_manager = mgr  # type: ignore[assignment]
    fake_self = SimpleNamespace(computer=comp)

    with pytest.raises(SMCPNamespaceError):
        await SMCPComputerClient.on_get_skills(fake_self, {"computer": "other", "req_id": "r1"})  # type: ignore[arg-type]

    assert mgr.enumerate_calls == []


@pytest.mark.asyncio
async def test_on_get_skills_triggers_lazy_discovery_and_returns_new_set(tmp_path: Path) -> None:
    """正向链路：handler 在取 registry **前** await 惰性发现，返回发现后的集合。"""
    from a2c_smcp.computer.socketio.client import SMCPComputerClient

    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    fake_self = SimpleNamespace(computer=comp)

    ret = await SMCPComputerClient.on_get_skills(
        fake_self, {"computer": "comp-317", "req_id": "r1"}  # type: ignore[arg-type]
    )

    assert [s["name"] for s in ret["skills"]] == ["mcp:a:demo"]
    assert mgr.enumerate_calls == ["a"], "handler 必须先触发惰性发现再取 registry"


@pytest.mark.asyncio
async def test_lazy_discovery_default_timeout_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comp = _computer(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowManager(_DetailedManager):
        async def enumerate_skill_resources(self, bundle_id: str | None = None) -> SkillResourceEnumeration:
            self.enumerate_calls.append(bundle_id)
            started.set()
            await release.wait()
            return self.full_listing

    mgr = _SlowManager()
    mgr.set_source("a", pairs=[], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    monkeypatch.setattr("a2c_smcp.computer.computer._GET_SKILLS_DISCOVERY_TIMEOUT", 0.05)

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await comp.aensure_skills_discovered()  # 默认 timeout 走模块常量（被 monkeypatch）
    elapsed = loop.time() - t0

    assert started.is_set()
    assert elapsed < 1.0, "默认超时必须有界（不随真实 15s 常量跑满）"
    release.set()
    await _settle(comp)


@pytest.mark.asyncio
async def test_lazy_discovery_skips_permanently_failing_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ENUMERATION_ERROR 记录失败 token+时间：冷却期内不重复吃满超时，冷却到期后允许再试。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    token = (object(), 1)
    mgr.set_source("a", pairs=[], status=SkillEnumerationStatus.ENUMERATION_ERROR, token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]

    await comp.aensure_skills_discovered(timeout=1)
    first_calls = len(mgr.enumerate_calls)
    assert first_calls == 1

    await comp.aensure_skills_discovered(timeout=1)
    assert len(mgr.enumerate_calls) == first_calls, "冷却期内同一 client 已失败 → 不重试"

    monkeypatch.setattr("a2c_smcp.computer.computer._SKILL_FAILED_RETRY_COOLDOWN", 0.0)
    await comp.aensure_skills_discovered(timeout=1)
    assert len(mgr.enumerate_calls) == first_calls + 1, "冷却到期后允许再试"


@pytest.mark.asyncio
async def test_boot_up_resets_skill_refresh_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from a2c_smcp.computer.mcp_clients.manager import MCPServerManager

    async def _noop_ainit(self: MCPServerManager, servers: object) -> None:
        return None

    monkeypatch.setattr(MCPServerManager, "ainitialize", _noop_ainit)
    comp = Computer(name="comp-317", skill_home=tmp_path / "home", auto_connect=False, auto_reconnect=False)
    comp._skill_refresh_stopped = True
    comp._skill_refresh_pending = {"x"}
    comp._skill_discovered_tokens["x"] = (object(), 1)
    comp._skill_refresh_failed_tokens["x"] = ((object(), 1), 0.0)

    await comp.boot_up()

    assert comp._skill_refresh_stopped is False
    assert comp._skill_refresh_pending == set()
    assert comp._skill_discovered_tokens == {}
    assert comp._skill_refresh_failed_tokens == {}
    await comp.shutdown()


@pytest.mark.asyncio
async def test_shutdown_cancels_inflight_refresh_task(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class _SlowManager(_DetailedManager):
        async def enumerate_skill_resources(self, bundle_id: str | None = None) -> SkillResourceEnumeration:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    mgr = _SlowManager()
    mgr.set_source("a", pairs=[], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    comp._on_mcp_client_lifecycle("a", "started")
    await asyncio.wait_for(started.wait(), timeout=2)

    await comp.shutdown()

    assert cancelled.is_set(), "shutdown 必须取消在途刷新任务"
    assert comp._skill_refresh_task is None


@pytest.mark.asyncio
async def test_full_restage_does_not_touch_sources_absent_from_snapshot(tmp_path: Path) -> None:
    """未出现在枚举快照的来源不是成功列表、也不是确认断开 → 不移除、不孤儿。"""
    comp = _computer(tmp_path)
    pkg = tmp_path / "ghostpkg"
    pkg.mkdir()
    (pkg / "SKILL.md").write_text(_SKILL_MD, encoding="utf-8")
    comp.skill_registry.register({"name": "mcp:ghost:demo", "source": "mcp:ghost", "path": str(pkg)})

    mgr = _DetailedManager()  # 快照为空：ghost 无活跃 client
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()

    assert comp.skill_registry.resolve("mcp:ghost:demo") is not None, "未枚举来源不得被移除/孤儿"


@pytest.mark.asyncio
async def test_lazy_timeout_response_not_rewritten_by_later_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """超时返回当前集合；later 完成轮只影响后续读取（已返回集合不被反向改写），且完成轮必发通知。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    token = (object(), 1)
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()
    assert comp.skill_registry.resolve("mcp:a:demo") is not None
    notified = _spy_notify(comp, monkeypatch)

    started = asyncio.Event()
    release = asyncio.Event()
    empty_listing = _listing([], statuses={"a": SkillEnumerationStatus.OK}, tokens={"a": token})

    class _SlowManager(_DetailedManager):
        async def enumerate_skill_resources(self, bundle_id: str | None = None) -> SkillResourceEnumeration:
            self.enumerate_calls.append(bundle_id)
            started.set()
            await release.wait()
            return empty_listing

    slow = _SlowManager()
    slow.set_source("a", pairs=[], token=token)
    comp.mcp_manager = slow  # type: ignore[assignment]
    comp._skill_discovered_tokens.clear()  # 强制 lazy 触发

    await comp.aensure_skills_discovered(timeout=0.05)
    assert started.is_set()
    captured = [s["name"] for s in comp.get_skills()]
    assert captured == ["mcp:a:demo"], "超时应返回当前活跃集合（不清空既有 refs）"

    release.set()
    await _settle(comp)

    assert captured == ["mcp:a:demo"], "已返回的集合不得被 later 完成反向改写"
    assert comp.get_skills() == [], "后续读取看到完成轮的移除结果"
    assert notified, "完成轮即使只做移除也必须补发 update_skills"


@pytest.mark.asyncio
async def test_removed_skill_not_restored_on_reconnect(tmp_path: Path) -> None:
    """成功全量列表缺席 → 移除；后续重连（成功列表仍缺席）不恢复；重新出现在成功列表才重装。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()
    assert comp.skill_registry.resolve("mcp:a:demo") is not None

    # 成功全量列表（同连接）缺席 → 移除
    mgr.set_source("a", pairs=[], token=(object(), 1))
    await comp._restage_mcp_skills()
    assert "mcp:a:demo" not in comp.skill_registry

    # 重连（新 client）成功列表仍缺席 → 仍不恢复
    mgr.set_source("a", pairs=[], token=(object(), 2))
    await comp._restage_mcp_skills()
    assert "mcp:a:demo" not in comp.skill_registry, "被移除的技能重连不恢复"

    # 重新出现在成功列表 → 重新安装
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 3))
    await comp._restage_mcp_skills()
    assert comp.skill_registry.resolve("mcp:a:demo") is not None


@pytest.mark.asyncio
async def test_successful_list_removes_orphaned_entry_too(tmp_path: Path) -> None:
    """已孤儿条目若不在后续成功列表中 → 同样 unregister（不得被重连误当可恢复孤儿）。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()

    # 确认断开 → 孤儿
    mgr.usable.discard("a")
    comp._on_mcp_client_lifecycle("a", "stopped")
    assert comp.skill_registry.is_orphan("mcp:a:demo")

    # 重连后成功列表缺席 → 孤儿条目移除
    mgr.set_source("a", pairs=[], token=(object(), 2))
    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)
    assert "mcp:a:demo" not in comp.skill_registry


@pytest.mark.asyncio
async def test_successful_list_removal_then_readd_via_list_changed_reinstalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#323：成功列表移除 → 同 client 重新声明 + list_changed → 必须重装（list_changed 路径无条件重刷）。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    token = (object(), 1)
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()
    assert comp.skill_registry.resolve("mcp:a:demo") is not None

    # 成功全量列表移除 → unregister（移除权威）
    mgr.set_source("a", pairs=[], token=token)
    await comp._restage_mcp_skills()
    assert "mcp:a:demo" not in comp.skill_registry

    # 同 client 重新声明 + list_changed → 重装
    mgr.set_source("a", pairs=[("a", res)], token=token)
    _spy_notify(comp, monkeypatch)

    await comp._on_resource_list_changed_skills()

    assert comp.skill_registry.resolve("mcp:a:demo") is not None, "list_changed 必须无条件重刷并重装"


@pytest.mark.asyncio
async def test_list_changed_unconditionally_restages_and_gates_notify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#323：list_changed 无条件重刷（不再做全局集合比较）；wire 通知只由真实变化门控。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    token = (object(), 1)
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()  # 基线注册
    notified = _spy_notify(comp, monkeypatch)
    calls_before = len(mgr.enumerate_calls)

    await comp._on_resource_list_changed_skills()  # 同内容：无真实变化

    assert len(mgr.enumerate_calls) == calls_before + 1, "list_changed 必须无条件触发一轮全量枚举"
    assert comp.skill_registry.resolve("mcp:a:demo") is not None
    assert notified == [], "无真实变化的轮次不得发 server:update_skills"

    # 成功空列表 → 移除（真实变化）→ 必须通知
    mgr.set_source("a", pairs=[], token=token)
    await comp._on_resource_list_changed_skills()

    assert comp.skill_registry.resolve("mcp:a:demo") is None
    assert notified, "真实移除必须发 server:update_skills"


@pytest.mark.asyncio
async def test_list_changed_restages_when_shared_uri_kept_by_other_source(tmp_path: Path) -> None:
    """#323 核心：a/b 共享同一 skill:// URI；a 的成功空列表 → a 移除、b 保留（source-blind 并集会短路）。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    token_a = (object(), 1)
    token_b = (object(), 2)
    shared = _mounted("skill://shared/demo", tmp_path / "src-shared")
    mgr.set_source("a", pairs=[("a", shared)], token=token_a)
    mgr.set_source("b", pairs=[("b", shared)], token=token_b)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()
    assert comp.skill_registry.resolve("mcp:a:demo") is not None
    assert comp.skill_registry.resolve("mcp:b:demo") is not None

    # a 的成功全量列表不再包含该 URI（b 仍持有 → 全局并集不变）
    mgr.set_source("a", pairs=[], token=token_a)
    await comp._on_resource_list_changed_skills()

    assert comp.skill_registry.resolve("mcp:a:demo") is None, "a 的移除不得被全局并集短路"
    assert comp.skill_registry.resolve("mcp:b:demo") is not None, "b 不得被 a 的移除牵连"

    # a 重新声明 → 重装
    mgr.set_source("a", pairs=[("a", shared)], token=token_a)
    await comp._on_resource_list_changed_skills()
    assert comp.skill_registry.resolve("mcp:a:demo") is not None, "a 重新声明必须重装"


@pytest.mark.asyncio
async def test_await_skill_refresh_lock_timeout_marks_notify_on_complete(tmp_path: Path) -> None:
    """#323 覆盖补齐：等待外部全量轮超时 → 登记待补发来源（不硬错、不抛）。"""
    comp = _computer(tmp_path)
    await comp._skill_refresh_lock.acquire()
    try:
        await comp._await_skill_refresh_lock(0.01, {"a"})
        assert "a" in comp._skill_notify_on_complete, "超时来源必须登记，完成轮补发 update_skills"
    finally:
        comp._skill_refresh_lock.release()


@pytest.mark.asyncio
async def test_await_skill_refresh_lock_success_keeps_markers_for_covering_round(tmp_path: Path) -> None:
    """#323 审查：获锁成功**不得**盲清待补发标记——只有覆盖轮（settlement）才能清对应来源。"""
    comp = _computer(tmp_path)
    comp._skill_notify_on_complete.update({"a", "z"})

    await comp._await_skill_refresh_lock(1.0, {"a"})

    assert comp._skill_notify_on_complete == {"a", "z"}, "未覆该来源的轮次不得清标记（否则 §4.4 补发永久丢失）"
    assert not comp._skill_refresh_lock.locked()


@pytest.mark.asyncio
async def test_external_round_settles_lazy_timeout_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#323 审查 🔴：外部全量轮完成时必须结算 lazy 超时补发——即使 registry 无变化（§4.4 MUST）。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    token = (object(), 1)
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()  # 基线注册
    revision = comp.skill_registry.revision
    notified = _spy_notify(comp, monkeypatch)
    comp._skill_notify_on_complete.update({"a", "z"})  # a=本轮覆盖；z=未覆盖（须保留）

    await comp._on_resource_list_changed_skills()  # 外部全量轮（无 registry 变化）

    assert comp.skill_registry.revision == revision, "本轮无真实变化"
    assert notified, "lazy 超时覆盖来源的完成轮 MUST 补发 server:update_skills"
    assert comp._skill_notify_on_complete == {"z"}, "只结算本轮覆盖的来源，未覆盖标记不得被清"


@pytest.mark.asyncio
async def test_list_changed_revision_fallback_notifies_on_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#323 审查 🟡：异常轮可能已产生部分 registry 变更 → 与后台 loop 同口径按 revision 补发通知。"""
    comp = _computer(tmp_path)
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    notified = _spy_notify(comp, monkeypatch)

    async def _partial_then_boom(bundle_id: str | None = None) -> list[str]:
        comp.skill_registry.register(
            {"name": "mcp:a:partial", "source": "mcp:a", "uri": "skill://a/partial", "path": str(pkg), "description": "d"}
        )
        raise RuntimeError("stage exploded mid-round")

    monkeypatch.setattr(comp, "_restage_mcp_skills", _partial_then_boom)

    await comp._on_resource_list_changed_skills()

    assert notified, "异常轮的部分 registry 变更必须补发 update_skills"


@pytest.mark.asyncio
async def test_refresh_report_lists_fail_closed_dropped_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#323 审查 🟡：fail-closed unregister 的 name 必须进入结构化报告的 skills_removed。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    other_src = tmp_path / "src-other"
    other_src.mkdir(parents=True)
    (other_src / "SKILL.md").write_text("---\nname: other\ndescription: other skill\n---\n# other\n", encoding="utf-8")
    other = Resource(uri="skill://a/other", name="other", _meta={"source": "mounted", "mount_dir": str(other_src)})
    mgr.set_source("a", pairs=[("a", res), ("a", other)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()
    assert comp.skill_registry.resolve("mcp:a:demo") is not None

    real_rename = Path.rename

    def flaky_rename(self: Path, target: str | Path) -> Path:
        tgt = Path(target)
        # 只打击 demo：换入失败 + 回滚失败 → 旧版丢失 → fail-closed unregister。
        if self.name.startswith(".staging-") and tgt.name == "demo":
            raise OSError("work->final failure")
        if self.name.startswith(".old-") and self.name.endswith("-demo"):
            raise OSError("rollback failure")
        return real_rename(self, tgt)

    monkeypatch.setattr(Path, "rename", flaky_rename)

    result = await comp.arefresh_mcp_skills()

    assert "mcp:a:demo" in result.skills_removed, "fail-closed 丢 ref 必须进入结构化 removed 报告"
    assert result.registry_changed is True
    assert comp.skill_registry.resolve("mcp:a:demo") is None
    assert comp.skill_registry.resolve("mcp:a:other") is not None, "同 source 其它 skill 不受累"


class _LegacyManager:
    """旧式 duck-typed manager：只有 list_skill_resources（无 enumerate）→ detailed=False 降级报告。"""

    def __init__(self, pairs: list[tuple[str, Resource]]) -> None:
        self._pairs = pairs

    async def list_skill_resources(self, bundle_id: str | None = None) -> list[tuple[str, Resource]]:
        if bundle_id is None:
            return list(self._pairs)
        return [(bid, res) for bid, res in self._pairs if bid == bundle_id]

    def get_server_config(self, bundle_id: str) -> SimpleNamespace:
        return SimpleNamespace(name=bundle_id)


@pytest.mark.asyncio
async def test_legacy_report_lists_fail_closed_dropped_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#323 审查：legacy manager（detailed=False）同样须在 skills_removed 报告 fail-closed 丢弃的 name。"""
    comp = _computer(tmp_path)
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    other_src = tmp_path / "src-other"
    other_src.mkdir(parents=True)
    (other_src / "SKILL.md").write_text("---\nname: other\ndescription: other skill\n---\n# other\n", encoding="utf-8")
    other = Resource(uri="skill://a/other", name="other", _meta={"source": "mounted", "mount_dir": str(other_src)})
    comp.mcp_manager = _LegacyManager([("a", res), ("a", other)])  # type: ignore[assignment]
    await comp._restage_mcp_skills()
    assert comp.skill_registry.resolve("mcp:a:demo") is not None

    real_rename = Path.rename

    def flaky_rename(self: Path, target: str | Path) -> Path:
        tgt = Path(target)
        if self.name.startswith(".staging-") and tgt.name == "demo":
            raise OSError("work->final failure")
        if self.name.startswith(".old-") and self.name.endswith("-demo"):
            raise OSError("rollback failure")
        return real_rename(self, tgt)

    monkeypatch.setattr(Path, "rename", flaky_rename)

    result = await comp.arefresh_mcp_skills()

    assert "mcp:a:demo" in result.skills_removed, "legacy 降级报告同样不得漏报 fail-closed 丢弃"
    assert result.registry_changed is True
    assert comp.skill_registry.resolve("mcp:a:other") is not None


@pytest.mark.asyncio
async def test_lazy_timeout_during_external_round_emits_after_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#323 审查：真实时序——慢外部全量轮持锁在途 → lazy 超时 → 释放后 MUST 补发并清标记（§4.4）。

    该外部轮本身无 registry 变化（同内容），补发只能来自 ``_settle_skill_refresh_notifications``
    对「本轮覆盖的超时来源」的结算，而非 ``outcome.notify``。
    """
    comp = _computer(tmp_path)
    token_old = (object(), 1)
    token_new = (object(), 2)
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr = _DetailedManager()
    mgr.set_source("a", pairs=[("a", res)], token=token_old)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()  # 基线注册（discovered token = old）
    revision = comp.skill_registry.revision
    notified = _spy_notify(comp, monkeypatch)

    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowManager(_DetailedManager):
        async def enumerate_skill_resources(self, bundle_id: str | None = None) -> SkillResourceEnumeration:
            started.set()
            await release.wait()
            return self.full_listing

    slow = _SlowManager()
    slow.set_source("a", pairs=[("a", res)], token=token_new)  # 新 token → lazy 需要覆盖该源
    comp.mcp_manager = slow  # type: ignore[assignment]

    external = asyncio.create_task(comp._on_resource_list_changed_skills())  # list_changed 外部全量轮
    await asyncio.wait_for(started.wait(), timeout=2)

    await comp.aensure_skills_discovered(timeout=0.01)  # 等待该外部轮超时 → 标记 {"a"}
    assert "a" in comp._skill_notify_on_complete
    assert comp.skill_registry.revision == revision

    release.set()
    await external

    assert comp.skill_registry.revision == revision, "外部轮无 registry 变化（补发不得来自 changed）"
    assert notified, "覆盖轮完成后 MUST 补发 server:update_skills（惰性超时，§4.4）"
    assert comp._skill_notify_on_complete == set(), "覆盖来源的待补发标记须在结算后清除"


@pytest.mark.asyncio
async def test_partial_failure_round_still_notifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """🟡7：刷新轮中途异常也可能已产生部分 registry 变更 → 仍须补发通知。"""
    import a2c_smcp.computer.computer as computer_mod

    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    pkg = tmp_path / "pkg"
    pkg.mkdir()

    async def _boom(*args: object, **kwargs: object) -> object:
        comp.skill_registry.register(
            {
                "name": "mcp:a:partial",
                "source": "mcp:a",
                "uri": "skill://a/demo",
                "path": str(pkg),
                "description": "d",
            }
        )
        raise RuntimeError("stage exploded mid-round")

    monkeypatch.setattr(computer_mod, "stage_mcp_skills_ex", _boom)
    notified = _spy_notify(comp, monkeypatch)

    comp._on_mcp_client_lifecycle("a", "started")
    await _settle(comp)

    assert notified, "失败轮的部分 registry 变更必须补发 update_skills"


@pytest.mark.asyncio
async def test_enumeration_failure_keeps_get_skill_working(tmp_path: Path) -> None:
    """枚举失败（连接存活、不断开）→ refs 保留且 get_skill 仍可解析；不移除不孤儿。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()
    ref = comp.skill_registry.resolve("mcp:a:demo")
    assert ref is not None

    mgr.set_source("a", pairs=[], status=SkillEnumerationStatus.ENUMERATION_ERROR, token=(object(), 1))
    await comp._restage_mcp_skills()

    assert comp.skill_registry.resolve("mcp:a:demo") == ref, "失败列表不得移除/覆盖既有 ref"


@pytest.mark.asyncio
async def test_lazy_timeout_notifies_after_completion_even_without_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """lazy 超时后，当前轮完成时必须补发 notify（即使集合未变）。"""
    comp = _computer(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    token = (object(), 1)
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    # 先正常注册一次，使最终轮集合不变
    mgr = _DetailedManager()
    mgr.set_source("a", pairs=[("a", res)], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp._restage_mcp_skills()
    revision = comp.skill_registry.revision
    notified = _spy_notify(comp, monkeypatch)

    class _SlowManager(_DetailedManager):
        async def enumerate_skill_resources(self, bundle_id: str | None = None) -> SkillResourceEnumeration:
            started.set()
            await release.wait()
            return self.scoped_listings["a"]

    slow = _SlowManager()
    slow.set_source("a", pairs=[("a", res)], token=token)
    comp.mcp_manager = slow  # type: ignore[assignment]
    comp._skill_discovered_tokens.clear()  # 强制 lazy 触发

    await comp.aensure_skills_discovered(timeout=0.05)
    assert started.is_set()
    assert comp.skill_registry.revision == revision

    release.set()
    await _settle(comp)

    assert comp.skill_registry.revision == revision
    assert notified, "lazy 超时后的完成轮即使无变化也必须补发 update_skills"


@pytest.mark.asyncio
async def test_list_changed_storm_coalesces_to_one_extra_restage(tmp_path: Path) -> None:
    """#323：在途风暴不按通知数放大（至多补跑一轮），且补跑轮必须反映最后一次变更（不丢尾）。"""
    comp = _computer(tmp_path)
    mgr = _DetailedManager()
    token = (object(), 1)
    mgr.set_source("a", pairs=[], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]

    calls: list[str | None] = []
    entered = asyncio.Event()
    release = asyncio.Event()
    orig = comp._restage_mcp_skills

    async def gated(bundle_id: str | None = None) -> list[str]:
        calls.append(bundle_id)
        if len(calls) == 1:
            # 首轮先按启动时状态枚举（空）后卡住，模拟慢轮次；后续通知只能标脏。
            result = await orig(bundle_id)
            entered.set()
            await release.wait()
            return result
        return await orig(bundle_id)

    comp._restage_mcp_skills = gated  # type: ignore[method-assign]

    await comp._on_manager_change(SimpleNamespace(root=ResourceListChangedNotification()))
    await asyncio.wait_for(entered.wait(), timeout=2)

    # 在途期间：source 真实变化 + 20 条 list_changed（布尔脏位，不得放大成 20 轮）
    res = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[("a", res)], token=token)
    for _ in range(20):
        await comp._on_manager_change(SimpleNamespace(root=ResourceListChangedNotification()))

    release.set()
    while True:
        task = comp._resource_refresh_task
        if task is None or task.done():
            break
        await task

    assert calls == [None, None], "在途风暴只允许一轮补跑，不得按通知数放大"
    assert comp.skill_registry.resolve("mcp:a:demo") is not None, "补跑轮必须反映最后一次变更（不丢尾）"
    await comp._skill_debouncer.aflush()
