# -*- coding: utf-8 -*-
# filename: test_skill_refresh_result.py
# @Time    : 2026/12/08
# @Author  : JQQ
# @Email   : jqq1716@gmail.com
# @Software: PyCharm
"""
#317 B：公共结构化 MCP SKILL 刷新结果（``Computer.arefresh_mcp_skills*``）单元测试。

覆盖 / Coverage:
- 状态矩阵：SUCCESS / SUCCESS_EMPTY / PARTIAL_SUCCESS / ALL_SERVERS_FAILED / SUPERSEDED / UNAVAILABLE；
  能力缺失（NO_RESOURCES_CAPABILITY）不是失败；
- 按 bundle 定位：枚举失败 / 物化失败 / 注册拒绝 / 成功与移除明细；
- scoped 非活跃 → 不枚举、标孤儿、SUCCESS_EMPTY；未知/非法 bundle；
- 代际：枚举后 token 换代 → SUPERSEDED、不复活；manager 被 attach 替换 → SUPERSEDED；
- 并发：两个公共刷新串行（enumerate 最大并发 = 1）；取消释放锁；
- 旧式 manager 降级报告；user 源隔离；lazy 超时补发结算。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from mcp.types import Resource

import a2c_smcp.computer.computer as computer_mod
from a2c_smcp.computer.computer import Computer
from a2c_smcp.computer.mcp_clients.skill_enumeration import (
    SkillEnumerationStatus,
    SkillResourceEnumeration,
    SkillSourceEnumeration,
)
from a2c_smcp.computer.skills.refresh import (
    SkillRefreshResult,
    SkillRefreshScope,
    SkillRefreshStatus,
    SkillServerOutcome,
    SkillServerOutcomeKind,
    SkillServerRefresh,
    derive_status,
)

_SKILL_MD = "---\nname: {name}\ndescription: {name} skill\n---\n# {name}\n"


# ── doubles ─────────────────────────────────────────────────────────────────
class _RefreshManager:
    """多 source 详细 manager：可注入枚举状态/失败、并发门闩、返回前 token 换代。"""

    def __init__(self) -> None:
        self._sources: dict[str, SkillSourceEnumeration] = {}
        self._pairs: dict[str, list[Resource]] = {}
        self._tokens: dict[str, tuple[object, int]] = {}
        self.usable: set[str] = set()
        self.enumerate_calls: list[str | None] = []
        self.max_inflight = 0
        self._inflight = 0
        self.gate: asyncio.Event | None = None
        self.started = asyncio.Event()
        self.before_return: Any = None
        self.lifecycle_callback: Any = None

    def set_source(
        self,
        bundle_id: str,
        *,
        pairs: list[Resource] | None = None,
        status: SkillEnumerationStatus = SkillEnumerationStatus.OK,
        token: tuple[object, int] | None = None,
        usable: bool = True,
        error: str | None = None,
    ) -> None:
        self._sources[bundle_id] = SkillSourceEnumeration(status, error)
        self._pairs[bundle_id] = list(pairs or [])
        if token is not None:
            self._tokens[bundle_id] = token
        if usable:
            self.usable.add(bundle_id)
        else:
            self.usable.discard(bundle_id)

    def _listing(self, bundle_id: str | None) -> SkillResourceEnumeration:
        bids = [bid for bid in self._sources if bundle_id is None or bid == bundle_id]
        pairs = [(bid, resource) for bid in bids for resource in self._pairs[bid]]
        sources = {bid: self._sources[bid] for bid in bids}
        tokens = {bid: self._tokens[bid] for bid in bids if bid in self._tokens}
        if bundle_id is not None and bundle_id not in sources:
            sources[bundle_id] = SkillSourceEnumeration(
                SkillEnumerationStatus.CLIENT_UNAVAILABLE, "client not active"
            )
        return SkillResourceEnumeration(pairs=pairs, sources=sources, tokens=tokens, detailed=True)

    async def enumerate_skill_resources(self, bundle_id: str | None = None) -> SkillResourceEnumeration:
        self.enumerate_calls.append(bundle_id)
        self._inflight += 1
        self.max_inflight = max(self.max_inflight, self._inflight)
        try:
            self.started.set()
            if self.gate is not None:
                await self.gate.wait()
            listing = self._listing(bundle_id)
            if self.before_return is not None:
                self.before_return()
            return listing
        finally:
            self._inflight -= 1

    def active_skill_source_tokens(self) -> dict[str, tuple[object, int]]:
        return {bid: token for bid, token in self._tokens.items() if bid in self.usable}

    def has_usable_client(self, bundle_id: str) -> bool:
        return bundle_id in self.usable

    def skill_source_token(self, bundle_id: str) -> tuple[object, int] | None:
        return self._tokens.get(bundle_id) if bundle_id in self.usable else None

    def set_client_lifecycle_callback(self, callback: Any) -> None:
        self.lifecycle_callback = callback

    async def aclose(self) -> None:
        return None


class _LegacyManager:
    """旧式 duck-typed manager：只有 ``list_skill_resources``（无详细枚举面）。"""

    def __init__(self, pairs: list[tuple[str, Resource]]) -> None:
        self._pairs = pairs
        self.calls: list[str | None] = []

    async def list_skill_resources(
        self, bundle_id: str | None = None
    ) -> list[tuple[str, Resource]]:
        self.calls.append(bundle_id)
        if bundle_id is None:
            return list(self._pairs)
        return [(bid, resource) for bid, resource in self._pairs if bid == bundle_id]

    async def aclose(self) -> None:
        return None


def _mounted(uri: str, src: Path, name: str = "demo") -> Resource:
    src.mkdir(parents=True, exist_ok=True)
    (src / "SKILL.md").write_text(_SKILL_MD.format(name=name), encoding="utf-8")
    return Resource(
        uri=uri,
        name=uri.rsplit("/", 1)[-1],
        _meta={"source": "mounted", "mount_dir": str(src)},
    )


def _computer(tmp_path: Path) -> Computer:
    comp = Computer(
        name="comp-refresh-result",
        skill_home=tmp_path / "home",
        auto_connect=False,
        auto_reconnect=False,
    )
    assert comp.skill_home == (tmp_path / "home").resolve(), "公共路径解析 SKILL Home"
    return comp


def _seed_ref(
    comp: Computer,
    *,
    name: str,
    source: str,
    uri: str | None = None,
    path: Path | None = None,
) -> None:
    ref: dict[str, Any] = {
        "name": name,
        "source": source,
        "path": str(path or comp.skill_home),
        "description": "seed",
    }
    if uri is not None:
        ref["uri"] = uri
    assert comp.skill_registry.register(ref) is True


def _spy_notify(comp: Computer, monkeypatch: pytest.MonkeyPatch) -> list[None]:
    calls: list[None] = []

    def spy() -> None:
        calls.append(None)

    monkeypatch.setattr(comp._skill_debouncer, "mark_dirty", spy)
    return calls


# ── 纯函数：状态推导表 ─────────────────────────────────────────────────────
def _row(kind: SkillServerOutcomeKind, failures: tuple[Any, ...] = ()) -> SkillServerRefresh:
    return SkillServerRefresh(
        bundle_id="a",
        outcome=SkillServerOutcome(kind),
        materialization_failures=failures,
    )


def test_derive_status_matrix() -> None:
    assert (
        derive_status(servers=[_row(SkillServerOutcomeKind.SUCCESS)], active_skill_count=1)
        is SkillRefreshStatus.SUCCESS
    )
    assert (
        derive_status(servers=[_row(SkillServerOutcomeKind.SUCCESS)], active_skill_count=0)
        is SkillRefreshStatus.SUCCESS_EMPTY
    )
    assert derive_status(servers=[], active_skill_count=0) is SkillRefreshStatus.SUCCESS_EMPTY
    assert derive_status(servers=[], active_skill_count=2) is SkillRefreshStatus.SUPERSEDED
    assert (
        derive_status(
            servers=[_row(SkillServerOutcomeKind.SUCCESS), _row(SkillServerOutcomeKind.FAILED)],
            active_skill_count=1,
        )
        is SkillRefreshStatus.PARTIAL_SUCCESS
    )
    assert (
        derive_status(
            servers=[_row(SkillServerOutcomeKind.SUCCESS), _row(SkillServerOutcomeKind.SUPERSEDED)],
            active_skill_count=1,
        )
        is SkillRefreshStatus.PARTIAL_SUCCESS
    )
    assert (
        derive_status(servers=[_row(SkillServerOutcomeKind.FAILED)], active_skill_count=3)
        is SkillRefreshStatus.ALL_SERVERS_FAILED
    )
    assert (
        derive_status(
            servers=[_row(SkillServerOutcomeKind.FAILED), _row(SkillServerOutcomeKind.SUPERSEDED)],
            active_skill_count=0,
        )
        is SkillRefreshStatus.SUPERSEDED
    )
    # 能力缺失不是失败：单独 → 成功空集；与 OK 混合 → 成功。
    assert (
        derive_status(servers=[_row(SkillServerOutcomeKind.NO_RESOURCES_CAPABILITY)], active_skill_count=0)
        is SkillRefreshStatus.SUCCESS_EMPTY
    )
    assert (
        derive_status(
            servers=[
                _row(SkillServerOutcomeKind.SUCCESS),
                _row(SkillServerOutcomeKind.NO_RESOURCES_CAPABILITY),
            ],
            active_skill_count=1,
        )
        is SkillRefreshStatus.SUCCESS
    )
    # 物化失败（无其他失败）→ 部分成功。
    failure = ("bundle", "skill://a/x", "boom")
    assert (
        derive_status(
            servers=[_row(SkillServerOutcomeKind.SUCCESS, failures=(failure,))],
            active_skill_count=1,
        )
        is SkillRefreshStatus.PARTIAL_SUCCESS
    )
    # 旧式降级：只按活跃集合。
    assert (
        derive_status(servers=[], active_skill_count=1, detailed=False) is SkillRefreshStatus.SUCCESS
    )
    assert (
        derive_status(servers=[], active_skill_count=0, detailed=False)
        is SkillRefreshStatus.SUCCESS_EMPTY
    )


# ── 预条件 / UNAVAILABLE ───────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_unavailable_when_manager_or_home_missing(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.UNAVAILABLE
    assert report.scope is SkillRefreshScope.ALL

    comp.mcp_manager = _RefreshManager()  # type: ignore[assignment]
    comp._skill_home = None
    report = await comp.arefresh_mcp_skills_for("a")
    assert report.status is SkillRefreshStatus.UNAVAILABLE
    assert report.bundle_id == "a"


@pytest.mark.asyncio
async def test_unavailable_when_stopped_or_invalid_bundle(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    comp.mcp_manager = mgr  # type: ignore[assignment]
    comp._skill_refresh_stopped = True

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.UNAVAILABLE
    assert mgr.enumerate_calls == []

    comp._skill_refresh_stopped = False
    report = await comp.arefresh_mcp_skills_for("bad.id")
    assert report.status is SkillRefreshStatus.UNAVAILABLE
    assert report.bundle_id == "bad.id"
    assert mgr.enumerate_calls == []


# ── 成功 / 空集 / 幂等 ─────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_success_and_idempotent_refresh_notify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    token = (object(), 1)
    first = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[first], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    notified = _spy_notify(comp, monkeypatch)

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS
    assert report.registry_changed is True
    assert report.skills_registered == ("mcp:a:demo",)
    row = report.servers[0]
    assert row.bundle_id == "a"
    assert row.outcome.kind is SkillServerOutcomeKind.SUCCESS
    assert row.outcome.resources == 1
    assert notified, "集合变化必须发 update_skills"

    notified.clear()
    second = await comp.arefresh_mcp_skills()
    assert second.status is SkillRefreshStatus.SUCCESS
    assert second.registry_changed is False
    assert second.skills_registered == ("mcp:a:demo",), "staging 语义：刷新成功即列入 registered"
    assert notified == [], "无真实变化不得标脏"


@pytest.mark.asyncio
async def test_success_empty_on_authoritative_empty_list(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS_EMPTY
    assert report.servers[0].outcome.kind is SkillServerOutcomeKind.SUCCESS
    assert report.servers[0].outcome.resources == 0
    assert report.skills_registered == ()


@pytest.mark.asyncio
async def test_success_list_removes_absent_and_reports_removed(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    token = (object(), 1)
    one = _mounted("skill://a/one", tmp_path / "src-one", "one")
    two = _mounted("skill://a/two", tmp_path / "src-two", "two")
    mgr.set_source("a", pairs=[one, two], token=token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp.arefresh_mcp_skills()
    assert {skill["name"] for skill in comp.get_skills()} == {"mcp:a:one", "mcp:a:two"}

    mgr.set_source("a", pairs=[one], token=token)
    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS
    assert report.skills_removed == ("mcp:a:two",)
    assert report.servers[0].skills_removed == ("mcp:a:two",)
    assert comp.skill_registry.resolve("mcp:a:two") is None


# ── 部分失败 / 整体失败 / 能力缺失 ─────────────────────────────────────────
@pytest.mark.asyncio
async def test_partial_failure_retains_failed_source_refs(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    good = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[good], token=(object(), 1))
    mgr.set_source(
        "b",
        status=SkillEnumerationStatus.ENUMERATION_ERROR,
        token=(object(), 1),
        error="boom",
    )
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:b:kept", source="mcp:b", uri="skill://b/kept")

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.PARTIAL_SUCCESS
    rows = {row.bundle_id: row for row in report.servers}
    assert rows["a"].outcome.kind is SkillServerOutcomeKind.SUCCESS
    assert rows["b"].outcome.kind is SkillServerOutcomeKind.FAILED
    assert rows["b"].outcome.message == "boom"
    assert comp.skill_registry.resolve("mcp:b:kept") is not None, "失败列表不是移除权威"
    assert comp.skill_registry.is_orphan("mcp:b:kept") is False


@pytest.mark.asyncio
async def test_all_servers_failed(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source(
        "a", status=SkillEnumerationStatus.ENUMERATION_ERROR, token=(object(), 1), error="a boom"
    )
    mgr.set_source(
        "b", status=SkillEnumerationStatus.ENUMERATION_ERROR, token=(object(), 1), error="b boom"
    )
    comp.mcp_manager = mgr  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.ALL_SERVERS_FAILED
    assert {row.outcome.kind for row in report.servers} == {SkillServerOutcomeKind.FAILED}


@pytest.mark.asyncio
async def test_no_resources_capability_is_not_failure(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source(
        "a",
        status=SkillEnumerationStatus.UNSUPPORTED_CAPABILITY,
        token=(object(), 1),
        error="no resources",
    )
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:a:kept", source="mcp:a", uri="skill://a/kept")

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS
    assert report.servers[0].outcome.kind is SkillServerOutcomeKind.NO_RESOURCES_CAPABILITY
    assert comp.skill_registry.resolve("mcp:a:kept") is not None, "能力缺失按协议保留既有 refs"


# ── scoped 非活跃 / 非法 bundle ────────────────────────────────────────────
@pytest.mark.asyncio
async def test_scoped_inactive_orphans_without_enumerating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:a:kept", source="mcp:a", uri="skill://a/kept")
    notified = _spy_notify(comp, monkeypatch)

    report = await comp.arefresh_mcp_skills_for("a")
    assert mgr.enumerate_calls == [], "确认不可用不得枚举"
    assert report.status is SkillRefreshStatus.SUCCESS_EMPTY
    assert report.registry_changed is True
    assert report.servers[0].outcome.kind is SkillServerOutcomeKind.INACTIVE
    assert report.skills_orphaned == ("mcp:a:kept",)
    assert comp.skill_registry.is_orphan("mcp:a:kept") is True
    assert notified, "孤儿翻转必须通知"

    notified.clear()
    again = await comp.arefresh_mcp_skills_for("a")
    assert again.registry_changed is False
    assert again.skills_orphaned == ()
    assert notified == [], "无翻转不得重复通知"


# ── 代际 / manager 替换 ────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_stale_generation_after_enumeration_is_superseded(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    old_token = (object(), 1)
    resource = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[resource], token=old_token)
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:a:orphan", source="mcp:a", uri="skill://a/orphan")
    comp.skill_registry.mark_orphan("mcp:a:orphan")

    def flip() -> None:
        mgr._tokens["a"] = (object(), 2)

    mgr.before_return = flip
    report = await comp.arefresh_mcp_skills()

    assert report.status is SkillRefreshStatus.SUPERSEDED
    assert report.servers[0].outcome.kind is SkillServerOutcomeKind.SUPERSEDED
    assert comp.skill_registry.resolve("mcp:a:demo") is None, "旧代结果不得注册"
    assert comp.skill_registry.is_orphan("mcp:a:orphan") is True, "旧代结果不得复活孤儿"


@pytest.mark.asyncio
async def test_manager_swap_during_refresh_is_superseded(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[_mounted("skill://a/demo", tmp_path / "src-a")], token=(object(), 1))
    mgr.gate = asyncio.Event()
    comp.mcp_manager = mgr  # type: ignore[assignment]

    task = asyncio.create_task(comp.arefresh_mcp_skills())
    await asyncio.wait_for(mgr.started.wait(), timeout=2)
    comp.attach_mcp_manager(_RefreshManager())  # type: ignore[arg-type]
    mgr.gate.set()
    report = await asyncio.wait_for(task, timeout=2)

    assert report.status is SkillRefreshStatus.SUPERSEDED
    assert comp.get_skills() == [], "旧 manager 的结果不得提交"


# ── 物化失败 / 注册拒绝 / 整轮异常 ─────────────────────────────────────────
@pytest.mark.asyncio
async def test_materialization_failure_is_localized_and_retains_old_ref(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    broken = Resource(
        uri="skill://a/broken",
        name="broken",
        _meta={"source": "mounted", "mount_dir": str(tmp_path / "does-not-exist")},
    )
    mgr.set_source("a", pairs=[broken], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:a:old", source="mcp:a", uri="skill://a/broken")

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.PARTIAL_SUCCESS
    row = report.servers[0]
    assert row.outcome.kind is SkillServerOutcomeKind.SUCCESS
    assert len(row.materialization_failures) == 1
    failure = row.materialization_failures[0]
    assert failure.bundle_id == "a"
    assert failure.uri == "skill://a/broken"
    assert failure.message
    assert comp.skill_registry.resolve("mcp:a:old") is not None, "物化失败必须保留旧 ref"


@pytest.mark.asyncio
async def test_registry_refusal_is_reported(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    resource = _mounted("skill://a/demo", tmp_path / "src-a")
    mgr.set_source("a", pairs=[resource], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    # 同名不同 source 先占位 → staging 的 register_or_update 拒绝。
    _seed_ref(comp, name="mcp:a:demo", source="mcp:other", uri="skill://other/demo")

    report = await comp.arefresh_mcp_skills()
    row = report.servers[0]
    assert row.materialization_failures, "注册拒绝必须按 bundle 报告"
    assert "refused" in row.materialization_failures[0].message
    assert comp.skill_registry.resolve("mcp:a:demo")["source"] == "mcp:other", "先到者保留"


@pytest.mark.asyncio
async def test_round_exception_degrades_to_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]

    async def _partial_then_boom(
        manager: Any, registry: Any, home: Any, *, listing: Any, source_guard: Any
    ) -> Any:
        registry.register(
            {
                "name": "mcp:a:partial",
                "source": "mcp:a",
                "path": str(tmp_path),
                "description": "partial",
            }
        )
        raise RuntimeError("boom https://user:s3cret@host/repo.git")

    monkeypatch.setattr(computer_mod, "stage_mcp_skills_ex", _partial_then_boom)
    report = await comp.arefresh_mcp_skills()

    assert report.status is SkillRefreshStatus.PARTIAL_SUCCESS
    assert report.registry_changed is True
    assert "mcp:a:partial" in report.skills_registered
    assert report.error is not None and "s3cret" not in report.error

    comp.skill_registry.unregister("mcp:a:partial")

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("clean boom")

    monkeypatch.setattr(computer_mod, "stage_mcp_skills_ex", _boom)
    failed = await comp.arefresh_mcp_skills()
    assert failed.status is SkillRefreshStatus.ALL_SERVERS_FAILED
    assert failed.registry_changed is False


# ── 并发 / 取消 / lazy 补发 ────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_concurrent_public_refreshes_are_serialized(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[_mounted("skill://a/demo", tmp_path / "src-a")], token=(object(), 1))
    mgr.gate = asyncio.Event()
    comp.mcp_manager = mgr  # type: ignore[assignment]

    first = asyncio.create_task(comp.arefresh_mcp_skills())
    await asyncio.wait_for(mgr.started.wait(), timeout=2)
    second = asyncio.create_task(comp.arefresh_mcp_skills())
    await asyncio.sleep(0)
    assert mgr.max_inflight == 1, "单飞锁：第二个调用不得并发枚举"

    mgr.gate.set()
    reports = await asyncio.gather(first, second)
    assert all(report.status is SkillRefreshStatus.SUCCESS for report in reports)
    assert mgr.max_inflight == 1


@pytest.mark.asyncio
async def test_cancellation_releases_lock(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[], token=(object(), 1))
    mgr.gate = asyncio.Event()
    comp.mcp_manager = mgr  # type: ignore[assignment]

    task = asyncio.create_task(comp.arefresh_mcp_skills())
    await asyncio.wait_for(mgr.started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not comp._skill_refresh_lock.locked(), "取消必须释放单飞锁"

    mgr.gate.set()
    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS_EMPTY


@pytest.mark.asyncio
async def test_public_refresh_consumes_lazy_timeout_notify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[_mounted("skill://a/demo", tmp_path / "src-a")], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    await comp.arefresh_mcp_skills()  # 先覆盖
    comp._skill_notify_on_complete.add("a")
    notified = _spy_notify(comp, monkeypatch)

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS
    assert report.registry_changed is False
    assert notified, "被超时轮覆盖的完成轮即使无变化也必须补发"
    assert comp._skill_notify_on_complete == set()


# ── 隔离 / 旧式 manager ────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_user_source_untouched(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    _seed_ref(comp, name="user-skill", source="user")
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[_mounted("skill://a/demo", tmp_path / "src-a")], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS
    assert report.skills_registered == ("mcp:a:demo",)
    assert comp.skill_registry.resolve("user-skill") is not None
    assert comp.skill_registry.is_orphan("user-skill") is False


@pytest.mark.asyncio
async def test_legacy_manager_degraded_report(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    resource = _mounted("skill://a/demo", tmp_path / "src-a")
    legacy = _LegacyManager([("a", resource)])
    comp.mcp_manager = legacy  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS
    assert [row.bundle_id for row in report.servers] == ["a"]
    assert report.servers[0].outcome.kind is SkillServerOutcomeKind.SUCCESS
    assert report.skills_registered == ("mcp:a:demo",)
    assert report.registry_changed is True
    assert legacy.calls == [None]

    empty = _LegacyManager([])
    comp.mcp_manager = empty  # type: ignore[assignment]
    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS_EMPTY


@pytest.mark.asyncio
async def test_legacy_manager_reports_materialization_failure(tmp_path: Path) -> None:
    """旧式 manager 也不得把物化失败冒充完整成功：合成 per-source 行 → PARTIAL_SUCCESS。"""
    comp = _computer(tmp_path)
    good = _mounted("skill://a/good", tmp_path / "src-good", "good")
    broken = Resource(
        uri="skill://a/broken",
        name="broken",
        _meta={"source": "mounted", "mount_dir": str(tmp_path / "missing")},
    )
    legacy = _LegacyManager([("a", good), ("a", broken)])
    comp.mcp_manager = legacy  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.PARTIAL_SUCCESS
    assert report.skills_registered == ("mcp:a:good",)
    failure = report.servers[0].materialization_failures[0]
    assert failure.bundle_id == "a"
    assert failure.uri == "skill://a/broken"
    assert failure.message


@pytest.mark.asyncio
async def test_legacy_manager_cross_source_partial(tmp_path: Path) -> None:
    """跨源：一源成功 + 一源 failure-only → PARTIAL_SUCCESS，失败源行 FAILED。"""
    comp = _computer(tmp_path)
    good = _mounted("skill://a/good", tmp_path / "src-good", "good")
    broken = Resource(
        uri="skill://b/broken",
        name="broken",
        _meta={"source": "mounted", "mount_dir": str(tmp_path / "missing")},
    )
    legacy = _LegacyManager([("a", good), ("b", broken)])
    comp.mcp_manager = legacy  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.PARTIAL_SUCCESS
    rows = {row.bundle_id: row for row in report.servers}
    assert rows["a"].outcome.kind is SkillServerOutcomeKind.SUCCESS
    assert rows["b"].outcome.kind is SkillServerOutcomeKind.FAILED
    assert rows["b"].materialization_failures
    assert report.skills_registered == ("mcp:a:good",)


@pytest.mark.asyncio
async def test_legacy_manager_all_failed_reports_all_servers_failed(tmp_path: Path) -> None:
    """legacy 单源坏根零注册 → ALL_SERVERS_FAILED（不再伪装成 PARTIAL/成功）。"""
    comp = _computer(tmp_path)
    broken = Resource(
        uri="skill://b/broken",
        name="broken",
        _meta={"source": "mounted", "mount_dir": str(tmp_path / "missing")},
    )
    legacy = _LegacyManager([("b", broken)])
    comp.mcp_manager = legacy  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.ALL_SERVERS_FAILED
    assert report.servers[0].outcome.kind is SkillServerOutcomeKind.FAILED
    assert report.skills_registered == ()


def test_public_result_is_exported_from_host_surface() -> None:
    from a2c_smcp.computer import SkillRefreshResult as HostResult
    from a2c_smcp.computer.skills import SkillRefreshResult as SkillsResult

    assert HostResult is SkillRefreshResult
    assert SkillsResult is SkillRefreshResult


# ── 审查回归锁（#317 B 复审）─────────────────────────────────────────────
@pytest.mark.asyncio
async def test_unknown_but_valid_bundle_reports_inactive(tmp_path: Path) -> None:
    """语法合法但未配置/未激活的 id → INACTIVE + SUCCESS_EMPTY（与 rust scoped 分支一致）。

    宿主应以 inventory 校验 id；docstring 只承诺**语法非法** → UNAVAILABLE。
    """
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    comp.mcp_manager = mgr  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills_for("ghost-bundle")
    assert report.status is SkillRefreshStatus.SUCCESS_EMPTY
    assert report.servers[0].outcome.kind is SkillServerOutcomeKind.INACTIVE
    assert report.registry_changed is False
    assert mgr.enumerate_calls == []


@pytest.mark.asyncio
async def test_invalid_bundle_error_is_sanitized(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    comp.mcp_manager = mgr  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills_for("https://alice:s3cret@host/repo")
    assert report.status is SkillRefreshStatus.UNAVAILABLE
    assert report.error is not None
    assert "s3cret" not in report.error


@pytest.mark.asyncio
async def test_enumeration_error_message_is_sanitized(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source(
        "a",
        status=SkillEnumerationStatus.ENUMERATION_ERROR,
        token=(object(), 1),
        error="boom https://alice:s3cret@host/repo",
    )
    comp.mcp_manager = mgr  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills()
    message = report.servers[0].outcome.message
    assert message is not None
    assert "s3cret" not in message, "per-server 错误文案必须走同一脱敏出口"
    assert len(message) < 400, "宿主文案须截断（脱敏先于截断）"


@pytest.mark.asyncio
async def test_detailed_manager_without_tokens_does_not_report_superseded(tmp_path: Path) -> None:
    """detailed manager 的 OK 源无 token（旧式/第三方形态）→ 不得误报 SUPERSEDED。"""
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[_mounted("skill://a/demo", tmp_path / "src-a")], token=None)
    comp.mcp_manager = mgr  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS
    assert report.servers[0].outcome.kind is SkillServerOutcomeKind.SUCCESS
    assert comp.skill_registry.resolve("mcp:a:demo") is not None


@pytest.mark.asyncio
async def test_client_unavailable_same_token_fallback_orphans(tmp_path: Path) -> None:
    """CLIENT_UNAVAILABLE 且快照 token 与 discovered 一致 → 兜底标孤儿并进报告。"""
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    token = (object(), 1)
    mgr.set_source(
        "b",
        status=SkillEnumerationStatus.CLIENT_UNAVAILABLE,
        token=token,
        usable=False,
        error="client session is not usable",
    )
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:b:kept", source="mcp:b", uri="skill://b/kept")
    comp._skill_discovered_tokens["b"] = token

    report = await comp.arefresh_mcp_skills()
    # 已尝试但会话不可用按 rust 视为 failed（不是 INACTIVE 成功族）。
    assert report.status is SkillRefreshStatus.ALL_SERVERS_FAILED
    row = report.servers[0]
    assert row.outcome.kind is SkillServerOutcomeKind.FAILED
    assert row.skills_orphaned == ("mcp:b:kept",)
    assert report.skills_orphaned == ("mcp:b:kept",)
    assert comp.skill_registry.is_orphan("mcp:b:kept") is True


@pytest.mark.asyncio
async def test_detailed_manager_without_usability_probe_does_not_fabricate_inactive(tmp_path: Path) -> None:
    """detailed 但无 has_usable_client 面 → 三态 None：不得据此补 INACTIVE 行（也不误报 SUPERSEDED）。"""

    class _NoUsabilityManager(_RefreshManager):
        has_usable_client = None  # type: ignore[assignment]

    comp = _computer(tmp_path)
    mgr = _NoUsabilityManager()
    mgr.set_source("a", pairs=[_mounted("skill://a/demo", tmp_path / "src-a")], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:b:stale", source="mcp:b", uri="skill://b/stale")

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.SUCCESS
    assert {row.bundle_id for row in report.servers} == {"a"}, "None 不得当作不可用补 INACTIVE"
    assert comp.skill_registry.resolve("mcp:b:stale") is not None


@pytest.mark.asyncio
async def test_concurrent_lifecycle_orphan_not_attributed_to_refresh(tmp_path: Path) -> None:
    """gated 刷新期间 lifecycle 回调把 B 标孤儿 → 不得记到本轮 per-source/全局 skills_orphaned。"""
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[_mounted("skill://a/demo", tmp_path / "src-a")], token=(object(), 1))
    mgr.gate = asyncio.Event()
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:b:kept", source="mcp:b", uri="skill://b/kept")

    task = asyncio.create_task(comp.arefresh_mcp_skills())
    await asyncio.wait_for(mgr.started.wait(), timeout=2)
    comp._on_mcp_client_lifecycle("b", "stopped")
    assert comp.skill_registry.is_orphan("mcp:b:kept") is True, "前置：回调已标孤儿"

    mgr.gate.set()
    report = await asyncio.wait_for(task, timeout=2)

    assert report.status is SkillRefreshStatus.SUCCESS
    rows = {row.bundle_id: row for row in report.servers}
    assert rows["b"].outcome.kind is SkillServerOutcomeKind.INACTIVE
    assert rows["b"].skills_orphaned == ()
    assert report.skills_orphaned == (), "并发生命周期孤儿不得归因给本轮刷新"


@pytest.mark.asyncio
async def test_exception_path_does_not_attribute_concurrent_lifecycle_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """异常降级路径同样只报告本轮显式动作；并发回调孤儿不得把状态抬成 PARTIAL_SUCCESS。"""
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[_mounted("skill://a/demo", tmp_path / "src-a")], token=(object(), 1))
    mgr.gate = asyncio.Event()
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:b:kept", source="mcp:b", uri="skill://b/kept")

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("clean boom")

    monkeypatch.setattr(computer_mod, "stage_mcp_skills_ex", _boom)
    task = asyncio.create_task(comp.arefresh_mcp_skills())
    await asyncio.wait_for(mgr.started.wait(), timeout=2)
    comp._on_mcp_client_lifecycle("b", "stopped")
    mgr.gate.set()
    report = await asyncio.wait_for(task, timeout=2)

    assert report.status is SkillRefreshStatus.ALL_SERVERS_FAILED
    assert report.registry_changed is False
    assert report.skills_orphaned == ()
    assert comp.skill_registry.is_orphan("mcp:b:kept") is True


# ── 二审回归锁（PR #324）────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_exception_path_counts_orphan_recovery_as_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """孤儿→活跃恢复也是集合变化：异常路径必须计入 changed 并发 update_skills。"""
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:a:back", source="mcp:a", uri="skill://a/back")
    comp.skill_registry.mark_orphan("mcp:a:back")
    notified = _spy_notify(comp, monkeypatch)

    async def _recover_then_boom(manager: Any, registry: Any, home: Any, *, listing: Any, source_guard: Any) -> Any:
        assert registry.recover("mcp:a:back") is True
        raise RuntimeError("boom after recovery")

    monkeypatch.setattr(computer_mod, "stage_mcp_skills_ex", _recover_then_boom)
    report = await comp.arefresh_mcp_skills()

    assert report.status is SkillRefreshStatus.PARTIAL_SUCCESS
    assert report.registry_changed is True
    assert "mcp:a:back" in report.skills_registered
    assert notified, "复活后抛异常也必须补发 update_skills"


@pytest.mark.asyncio
async def test_client_unavailable_with_success_is_partial(tmp_path: Path) -> None:
    """[SUCCESS, CLIENT_UNAVAILABLE] → PARTIAL_SUCCESS（会话不可用按 failed，不是 INACTIVE）。"""
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[_mounted("skill://a/demo", tmp_path / "src-a")], token=(object(), 1))
    mgr.set_source(
        "b",
        status=SkillEnumerationStatus.CLIENT_UNAVAILABLE,
        token=(object(), 1),
        usable=False,
        error="client session is not usable",
    )
    comp.mcp_manager = mgr  # type: ignore[assignment]

    report = await comp.arefresh_mcp_skills()
    assert report.status is SkillRefreshStatus.PARTIAL_SUCCESS
    rows = {row.bundle_id: row for row in report.servers}
    assert rows["a"].outcome.kind is SkillServerOutcomeKind.SUCCESS
    assert rows["b"].outcome.kind is SkillServerOutcomeKind.FAILED


@pytest.mark.asyncio
async def test_shutdown_mid_refresh_superseded_then_unavailable(tmp_path: Path) -> None:
    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[], token=(object(), 1))
    mgr.gate = asyncio.Event()
    comp.mcp_manager = mgr  # type: ignore[assignment]

    task = asyncio.create_task(comp.arefresh_mcp_skills())
    await asyncio.wait_for(mgr.started.wait(), timeout=2)
    await comp.shutdown()
    mgr.gate.set()
    report = await asyncio.wait_for(task, timeout=2)

    assert report.status is SkillRefreshStatus.SUPERSEDED, "停机中途在途轮 → 代际作废"
    assert (await comp.arefresh_mcp_skills()).status is SkillRefreshStatus.UNAVAILABLE


@pytest.mark.asyncio
async def test_usable_probe_exception_skips_orphan(tmp_path: Path) -> None:
    """探针抛异常 ≠ 确认不可用：不得走 scoped 孤儿早退。"""

    class _ProbeErrorManager(_RefreshManager):
        def has_usable_client(self, bundle_id: str) -> bool:
            raise RuntimeError("probe down")

    comp = _computer(tmp_path)
    mgr = _ProbeErrorManager()
    mgr.set_source(
        "a", status=SkillEnumerationStatus.ENUMERATION_ERROR, token=(object(), 1), error="boom"
    )
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:a:kept", source="mcp:a", uri="skill://a/kept")

    report = await comp.arefresh_mcp_skills_for("a")
    assert comp.skill_registry.is_orphan("mcp:a:kept") is False, "探针故障不得标孤儿"
    assert comp.skill_registry.resolve("mcp:a:kept") is not None
    assert report.status is SkillRefreshStatus.ALL_SERVERS_FAILED

    # 生命周期回调同样保守：探针异常 ≠ 确认断开 → 不标孤儿。
    comp._on_mcp_client_lifecycle("a", "stopped")
    assert comp.skill_registry.is_orphan("mcp:a:kept") is False


@pytest.mark.asyncio
async def test_async_usable_probe_not_coerced_and_skips_orphan(tmp_path: Path) -> None:
    """第三方 async 探针：不得 bool(coroutine)；不可判定 → 不标孤儿、不报 never-awaited。"""

    class _AsyncProbeManager(_RefreshManager):
        async def has_usable_client(self, bundle_id: str) -> bool:  # type: ignore[override]
            return True

    comp = _computer(tmp_path)
    mgr = _AsyncProbeManager()
    mgr.set_source(
        "a", status=SkillEnumerationStatus.ENUMERATION_ERROR, token=(object(), 1), error="boom"
    )
    comp.mcp_manager = mgr  # type: ignore[assignment]
    _seed_ref(comp, name="mcp:a:kept", source="mcp:a", uri="skill://a/kept")

    # 直接锁住探针契约：async 面 → (None, True)，绝不 bool(coroutine)。
    assert comp._probe_usable_client(mgr, "a") == (None, True)
    assert comp._manager_usable_client_state(mgr, "a") is None

    report = await comp.arefresh_mcp_skills_for("a")
    assert comp.skill_registry.is_orphan("mcp:a:kept") is False
    assert report.status is SkillRefreshStatus.ALL_SERVERS_FAILED


@pytest.mark.asyncio
async def test_exception_error_redacts_validation_and_scp_like(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from pydantic import BaseModel, ConfigDict, ValidationError

    secret_key = "https://alice:s3cret@host/repo"

    class _M(BaseModel):
        model_config = ConfigDict(extra="forbid")
        x: int

    try:
        _M.model_validate({"x": 1, secret_key: 2})
    except ValidationError as exc:
        validation_exc: Exception = exc
    else:  # pragma: no cover
        raise AssertionError("expected ValidationError")
    # 前提：loc key 确实携带凭据（普通字段向量不判别）。
    assert "s3cret" in str(validation_exc)

    async def _raise(exc: Exception, *args: Any, **kwargs: Any) -> Any:
        raise exc

    comp = _computer(tmp_path)
    mgr = _RefreshManager()
    mgr.set_source("a", pairs=[], token=(object(), 1))
    comp.mcp_manager = mgr  # type: ignore[assignment]

    caplog.set_level(logging.ERROR)
    monkeypatch.setattr(computer_mod, "stage_mcp_skills_ex", lambda *a, **k: _raise(validation_exc))
    report = await comp.arefresh_mcp_skills()
    assert report.error is not None
    assert "alice" not in report.error and "s3cret" not in report.error, "loc key 凭据不得回显"
    assert "alice" not in caplog.text and "s3cret" not in caplog.text, "错误日志不得泄漏 loc key 凭据"

    caplog.clear()
    scp_exc = RuntimeError("git clone failed: alice:s3cret@host:repo.git")
    monkeypatch.setattr(computer_mod, "stage_mcp_skills_ex", lambda *a, **k: _raise(scp_exc))
    report = await comp.arefresh_mcp_skills()
    assert report.error is not None
    assert "s3cret" not in report.error and "s3cret" not in caplog.text, "scp-like 凭据必须脱敏"


def test_refresh_result_is_frozen_and_json_serializable() -> None:
    import dataclasses
    import json

    result = SkillRefreshResult(
        scope=SkillRefreshScope.ALL,
        status=SkillRefreshStatus.SUCCESS,
        servers=(
            SkillServerRefresh(
                bundle_id="a",
                outcome=SkillServerOutcome(SkillServerOutcomeKind.SUCCESS, resources=1),
                skills_registered=("mcp:a:demo",),
            ),
        ),
        skills_registered=("mcp:a:demo",),
        registry_changed=True,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.status = SkillRefreshStatus.SUCCESS_EMPTY  # type: ignore[misc]
    payload = json.dumps(dataclasses.asdict(result))
    assert '"success"' in payload
    assert "mcp:a:demo" in payload
