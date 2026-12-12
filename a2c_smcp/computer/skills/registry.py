# -*- coding: utf-8 -*-
# filename: registry.py
# @Time    : 2026/05/24
# @Author  : JQQ
# @Email   : jqq1716@gmail.com
# @Software: PyCharm
"""
Skill Registry：name → A2CSkillRef 物化索引（v0.2.1）
Skill Registry: name → A2CSkillRef materialized index (v0.2.1)

协议依据 / Protocol: a2c-smcp-protocol docs/specification/skill.md §1.5（校验失败不入册）、
                      §6（A2CSkillRef）、§8（变更检测 / 孤儿）、§9.2（name 寻址防越权）。
SDK 设计 / Design: python-sdk docs/design-0.2.1-skill-computer-management.md §5（registry）。

职责 / Responsibilities：
- **`name → A2CSkillRef` O(1) 精确匹配**：Registry 是 name→包根路径的**唯一**映射来源（§9.2
  「name 寻址防越权」——禁止从 name 推导 FS 路径；包根仅由本 Registry 经 name 解析）。
  The single source of truth for name→package-root resolution (no FS-path derivation from name).
- **生命周期三动作**（§8 变更检测）/ Three lifecycle ops：
    - :meth:`register` —— **新增**（含 source 回归时的孤儿恢复）；同名 **active** 冲突按 §1.5 拒绝。
    - :meth:`update`   —— **刷新**已注册 SKILL 的 ref（§8.2 ResourceUpdated：description/version/sha256
      等 frontmatter 派生值变化），原地替换；name 未注册 → 拒绝（新增走 register）。
    - :meth:`mark_orphan` / :meth:`recover` —— source 消失/回归时切换孤儿态（从 `get_skills` 排除/纳入）。
- **校验失败不入册**：name 非法（lexer）/ 缺包根绝对路径 / 同名 active 冲突 → 记 ERROR、**不**写入、
  **绝不**抛出（§1.5：SKILL 通道 batch 接口对部分失败健壮）。
  Validation failures are logged ERROR and skipped — never raised.
- **读取返回深拷贝**：:meth:`resolve` / :meth:`active_refs` 返回 ref 的 **deepcopy**，调用方（响应构造、
  frontmatter 剥离等）可安全就地改写而不污染 Registry 内部状态（A2CSkillRef 运行时为可变 dict）。
  Reads return deep copies so callers may mutate freely without aliasing Registry state.

线程模型 / Threading：Computer 单进程 asyncio 单线程驱动（事件处理器串行），故本 Registry 不加锁。
Single-threaded asyncio within one Computer process — no locking.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from a2c_smcp.computer.skills.home import SOURCE_MARKETPLACE
from a2c_smcp.computer.skills.naming import SkillNameError, parse_skill_name
from a2c_smcp.smcp import A2CSkillRef
from a2c_smcp.utils.logger import get_logger

logger = get_logger(__name__)


@dataclass(slots=True)
class _RegistryEntry:
    """Registry 内部条目 / Internal registry entry：物化 ref + 孤儿标记。"""

    ref: A2CSkillRef
    orphaned: bool = False


@dataclass(frozen=True, slots=True)
class SourceConflict:
    """
    一次**跨 source 拒绝**的记录（#257；对齐 rust-sdk#275 ``SkillSourceConflict``）/ One recorded refusal。

    Cross-source refusal is silently degraded (log ERROR, never raise, §1.5); callers (enable) need to know
    afterwards which names were refused so they can fail closed instead of reporting a false success — hence
    :meth:`SkillRegistry.drain_source_conflicts`.

    跨源拒绝是「记 ERROR、不抛」的静默降级（§1.5），调用方（enable）需要事后知道「本次 staging 究竟被拒了
    哪些 name」才能 fail-closed 而不是假成功——故由 :meth:`SkillRegistry.drain_source_conflicts` 取走。
    """

    name: str
    existing_source: object
    refused_source: object


class SkillRegistry:
    """
    name → A2CSkillRef 的内存物化索引 / In-memory materialized index of name → A2CSkillRef。

    由 staging 在物化后调用 :meth:`register` 入册、:meth:`update` 刷新；变更检测（§8）经
    :meth:`mark_orphan` / :meth:`recover` / :meth:`unregister` 维护活跃集；`client:get_skills`
    取 :meth:`active_refs`，`client:get_skill` / `client:get_blob` 经 :meth:`resolve` 拿包根
    （orphan 视为不存在）。
    """

    def __init__(self) -> None:
        self._entries: dict[str, _RegistryEntry] = {}
        self._source_conflicts: list[SourceConflict] = []
        # #317：单调修订号——只在**真实**变化（新增/引用变化/孤儿翻转/移除）时 +1。
        # 供刷新轮判断「本轮是否真的改了 registry」；`register_or_update` 的无变化刷新不递增。
        self._revision: int = 0

    @property
    def revision(self) -> int:
        """单调修订号 / Monotonic revision bumped only on real registry changes."""
        return self._revision

    def _validated_name(self, ref: A2CSkillRef, *, op: str) -> str | None:
        """
        共享入参校验 / Shared input validation：name 非空 + §1 lexer 合法 + path 必选且绝对。

        任一失败 → 记 ERROR、返回 ``None``（调用方据此 no-op，**不**抛）。
        """
        name = ref.get("name")
        if not name:
            logger.error("SkillRegistry.%s skipped: missing 'name' in ref=%r", op, ref)
            return None
        path = ref.get("path")
        if not path or not Path(path).is_absolute():
            logger.error("SkillRegistry.%s skipped name=%r: 'path' missing or not absolute (got %r)", op, name, path)
            return None
        try:
            parse_skill_name(name)
        except SkillNameError as e:
            logger.error("SkillRegistry.%s skipped: invalid name %r (%s)", op, name, e.reason)
            return None
        return name

    # ── 写入 / mutation ───────────────────────────────────────────────────
    def register(self, ref: A2CSkillRef) -> bool:
        """
        **新增**一个物化 SKILL / Register a newly materialized SKILL。

        校验（任一失败 → ERROR + ``False`` + no-op）见 :meth:`_validated_name`。校验通过后：
        - 同名条目不存在 → 写入活跃条目；
        - 同名 **active** 条目存在 → §1.5「拒绝第二注册者、保留先到者」→ ERROR + ``False``；
        - 同名 **orphan** 条目存在且 ``source`` 相同 → 视为 source 回归：用新 ref 替换并清除 orphan（恢复）→ ``True``；
        - 同名 **orphan** 条目存在但 ``source`` 不同 → 同 :meth:`register_or_update` 的跨 source 守卫：ERROR + ``False``
          （不得借孤儿复活通道换源，#257）。

        **活跃 SKILL 的内容刷新**（§8.2 ResourceUpdated）请用 :meth:`update`，**不要**用 register
        （否则命中 active 冲突分支被静默拒绝、保留旧 ref）。
        """
        name = self._validated_name(ref, op="register")
        if name is None:
            return False

        existing = self._entries.get(name)
        if existing is not None and not existing.orphaned:
            logger.error("SkillRegistry.register skipped: name %r already registered (keeping first registrant)", name)
            return False

        if existing is not None:  # 孤儿恢复 / orphan recovery
            if existing.ref.get("source") != ref.get("source"):
                self._note_source_conflict(name, existing.ref.get("source"), ref.get("source"))
                logger.error(
                    "SkillRegistry cross-source conflict: name %r registered as orphan by source %r; refusing ref from "
                    "source %r via register (keeping first registrant). %s",
                    name,
                    existing.ref.get("source"),
                    ref.get("source"),
                    self._cross_source_hint(name, existing.ref.get("source"), ref.get("source")),
                )
                return False
            logger.debug("SkillRegistry recovered orphaned skill via register name=%r", name)
        self._entries[name] = _RegistryEntry(ref=ref, orphaned=False)
        self._revision += 1
        return True

    def update(self, ref: A2CSkillRef) -> bool:
        """
        **刷新**已注册 SKILL 的 ref / Refresh the ref of an already-registered SKILL（§8.2 ResourceUpdated）。

        原地替换同名条目的 ref（active 或 orphan 皆可，替换后置为**活跃**——ResourceUpdated 蕴含该
        SKILL 当前存在）。name **未注册** → ERROR + ``False``（更新不创建新条目；新增走 :meth:`register`）。
        校验同 :meth:`register`（失败 → ERROR + ``False``，**不**改动既有条目）。
        """
        name = self._validated_name(ref, op="update")
        if name is None:
            return False
        if name not in self._entries:
            logger.error("SkillRegistry.update skipped: name %r not registered (use register for new skills)", name)
            return False
        existing = self._entries[name]
        if not existing.orphaned and existing.ref == ref:
            # 无变化刷新（连接/start 触发的重复物化）不递增 revision——避免虚假 update_skills 通知。
            return True
        self._entries[name] = _RegistryEntry(ref=ref, orphaned=False)
        self._revision += 1
        return True

    def register_or_update(self, ref: A2CSkillRef) -> bool:
        """
        幂等写入：已注册同名 → :meth:`update`（刷新 + 孤儿恢复），否则 :meth:`register` / Idempotent upsert。

        staging 重扫 / 跨 run 复现的统一入口（mcp 与 user 源共用），避免各处重复
        ``update(ref) if name in registry else register(ref)`` 惯用法。``name`` 缺失 / 未注册走 register
        分支，由其校验兜底（失败 → ERROR + ``False``）。

        **跨 source 守卫（#257）**：同名但 ``source`` 不同 → **保留先到者、拒新 ref、记 ERROR**（skill.md
        §1.5：已注册技能不得被后注册源静默覆盖）。孤儿条目同样 fail-closed——不得借"孤儿复活"通道换 source。
        同一 source 的刷新 / 孤儿复活行为**不变**；守卫刻意**不下沉**到 :meth:`update`——其语义是调用方
        明确表达的 ResourceUpdated 刷新，不参与"谁先注册"仲裁。
        """
        name = ref.get("name")
        if name is not None and name in self._entries:
            existing = self._entries[name]
            existing_source = existing.ref.get("source")
            new_source = ref.get("source")
            if existing_source != new_source:
                self._note_source_conflict(name, existing_source, new_source)
                logger.error(
                    "SkillRegistry cross-source conflict: name %r already registered by source %r; refusing ref from "
                    "source %r (keeping first registrant). %s",
                    name,
                    existing_source,
                    new_source,
                    self._cross_source_hint(name, existing_source, new_source),
                )
                return False
            return self.update(ref)
        return self.register(ref)

    def _note_source_conflict(self, name: str, existing_source: object, refused_source: object) -> None:
        """
        登记一次跨 source 拒绝 / Record one cross-source refusal（去重）。

        同一 ``(name, existing_source, refused_source)`` 只留一条：长驻 REPL 里 ``marketplace add/refresh`` /
        boot 重扫会反复 restage 同一被遮蔽 name，无去重则缓冲无上界增长（#257 复审 🟡8）。
        """
        conflict = SourceConflict(name=name, existing_source=existing_source, refused_source=refused_source)
        if conflict not in self._source_conflicts:
            self._source_conflicts.append(conflict)

    def drain_source_conflicts(self) -> list[SourceConflict]:
        """
        取走自上次 drain 以来的**跨 source 拒绝**记录 / Drain recorded cross-source refusals（#257）。

        staging 的跨源拒绝是静默降级（记 ERROR、不抛），enable 必须据此判「本次是否真被遮蔽」——用
        「plugin 名前缀 + source」猜会把「同 plugin 但 skill 名不同」的正常注册误判成冲突（#257 复审 🔴1）。
        """
        drained, self._source_conflicts = self._source_conflicts, []
        return drained

    @staticmethod
    def _cross_source_hint(name: str, existing_source: object, new_source: object) -> str:
        """
        跨 source 冲突的可判诊断 / Actionable diagnostics for a cross-source conflict（#257 决策 5/6）。

        Gives both derived ``<plugin>@<marketplace>`` ids when the marketplace shape is recoverable, plus a
        switch-provenance hint.

        marketplace 形态（2 段 name + ``marketplace:<mp>`` source）可完整派生 pid；其它形态退化为通用指引
        （跨形态 name 按段数互斥，实际不可碰撞）。
        """
        try:
            parsed = parse_skill_name(name)
        except SkillNameError:
            parsed = None
        if parsed is not None and parsed.kind == "marketplace" and parsed.plugin:
            prefix = f"{SOURCE_MARKETPLACE}:"
            pids = [
                f"{parsed.plugin}@{src[len(prefix):]}"
                for src in (existing_source, new_source)
                if isinstance(src, str) and src.startswith(prefix)
            ]
            if len(pids) == 2:
                return (
                    f"{pids[0]!r} currently owns this name in the registry; the copy from {pids[1]!r} is refused. To "
                    f"switch provenance, uninstall the current registrant first ('plugin uninstall {pids[0]}'), or — "
                    f"if {pids[0]!r} is not installed — remove its marketplace registration and retry."
                )
        return "Same name from different sources is refused; remove the shadowing source to switch provenance."

    def mark_orphan(self, name: str) -> bool:
        """把已注册 SKILL 标为孤儿（从活跃集排除，保留以便恢复）/ Mark a registered SKILL orphaned."""
        entry = self._entries.get(name)
        if entry is None:
            return False
        if not entry.orphaned:
            entry.orphaned = True
            self._revision += 1
            logger.debug("SkillRegistry marked orphan name=%r", name)
        return True

    def recover(self, name: str) -> bool:
        """恢复孤儿 SKILL（重新纳入活跃集）/ Recover an orphaned SKILL into the active set."""
        entry = self._entries.get(name)
        if entry is None or not entry.orphaned:
            return False
        entry.orphaned = False
        self._revision += 1
        logger.debug("SkillRegistry recovered orphan name=%r", name)
        return True

    def unregister(self, name: str) -> bool:
        """彻底移除一个 SKILL（孤儿与活跃皆可）/ Remove a SKILL entirely (active or orphaned)."""
        removed = self._entries.pop(name, None) is not None
        if removed:
            self._revision += 1
        return removed

    def active_names_for_source(self, predicate: Callable[[str], bool]) -> set[str]:
        """按 source 谓词取**活跃、非孤儿**的 name 集合（#317 per-source 孤儿对账用）。

        谓词由调用方提供；mcp 源应使用**精确相等** ``source == f"mcp:{bundle_id}"``（前缀会误伤
        ``mcp:srv2`` 之于 ``mcp:srv``）。
        """
        return {
            name
            for name, entry in self._entries.items()
            if not entry.orphaned and predicate(str(entry.ref.get("source", "") or ""))
        }

    def all_names_for_source(self, predicate: Callable[[str], bool]) -> set[str]:
        """按 source 谓词取**全部注册**（含孤儿）的 name 集合（#317 移除对账用）。

        成功全量列表中缺席的技能须 **移除**（unregister），已孤儿条目同样适用——否则它们会在后续
        重连时被误当作「可恢复孤儿」。
        """
        return {
            name
            for name, entry in self._entries.items()
            if predicate(str(entry.ref.get("source", "") or ""))
        }

    # ── 读取 / lookup（返回深拷贝，调用方可安全改写）──────────────────────
    def resolve(self, name: str) -> A2CSkillRef | None:
        """
        O(1) 活跃精确匹配 / O(1) active exact lookup。

        仅返回**活跃**（非孤儿）条目 ref 的**深拷贝**；name 未注册或已孤儿 → ``None``（调用方据此回
        `4014` / `4018`）。这是 name→包根的唯一解析入口（§9.2）。返回深拷贝，调用方就地改写不影响 Registry。
        Returns a deep copy of the ref for an active (non-orphan) entry; ``None`` otherwise.
        """
        entry = self._entries.get(name)
        if entry is None or entry.orphaned:
            return None
        return copy.deepcopy(entry.ref)

    def active_refs(self) -> list[A2CSkillRef]:
        """
        活跃 SKILL 的 ref 深拷贝列表（排除孤儿）/ Deep-copied active SKILL refs。

        供 `client:get_skills`（不排序、不去重）；逐个深拷贝，调用方构造响应/剥字段不污染 Registry。
        """
        return [copy.deepcopy(entry.ref) for entry in self._entries.values() if not entry.orphaned]

    def all_refs(self) -> list[tuple[A2CSkillRef, bool]]:
        """
        全部条目的 ``(ref 深拷贝, orphaned)``（含孤儿）/ Deep-copied ``(ref, orphaned)`` for every entry。

        供 CLI ``skill list``（§4.4）跨源扁平视图——需展示 orphan 标志，故 active 集（:meth:`active_refs`）
        不够。仅读、深拷贝，调用方就地改写不污染 Registry。
        """
        return [(copy.deepcopy(entry.ref), entry.orphaned) for entry in self._entries.values()]

    def is_orphan(self, name: str) -> bool:
        """name 是否为已注册的孤儿条目 / Whether name is a registered-but-orphaned entry。"""
        entry = self._entries.get(name)
        return entry is not None and entry.orphaned

    def __contains__(self, name: object) -> bool:
        """name 是否已注册（含孤儿）/ Whether name is registered (active or orphaned)。"""
        return name in self._entries

    def __len__(self) -> int:
        """已注册条目总数（含孤儿）/ Total registered entries (active + orphaned)。"""
        return len(self._entries)
