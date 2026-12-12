# 文件名: main.py
# @Time    : 2025/8/17 16:52
# @Author  : JQQ
# @Email   : jiaqia@qknode.com
# @Software: PyCharm

"""
计算机管理模块 Computer
==============================

该模块定义了 Computer 类，用于管理 MCP 服务器的生命周期、工具获取等功能。

This module defines the Computer class, which manages the lifecycle of MCP servers and provides tool retrieval functions.

类和方法均采用 Google 风格注释（中英文双语）。
All classes and methods use Google style docstrings (bilingual: Chinese and English).

依赖 Dependencies:
    - mcp
    - pydantic
    - a2c_smcp_cc.mcp_clients.manager
    - a2c_smcp_cc.mcp_clients.model
    - a2c_smcp_cc.socketio.smcp
    - a2c_smcp_cc.socketio.types
    - a2c_smcp_cc.utils.logger
"""

import asyncio
import contextlib
import inspect
import json
import os
import threading
import traceback
import weakref
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Optional

from mcp import Tool, types
from mcp.shared.session import RequestResponder
from mcp.types import (
    CallToolResult,
    Resource,
    ResourceListChangedNotification,
    ResourceUpdatedNotification,
    TextContent,
    ToolListChangedNotification,
)
from pydantic import BaseModel, TypeAdapter, ValidationError

from a2c_smcp.computer.base import BaseComputer
from a2c_smcp.computer.blob import (
    BlobResolver,
    BlobThresholds,
    BlobTooLargeError,
    BlobUploadStore,
    SkillBlobResolver,
    ToolspoolBlobResolver,
    ToolspoolBlobStore,
    default_thresholds,
)
from a2c_smcp.computer.blob.path_resolver import (
    PathPullResult,
    ProtectedPaths,
    ReadRoot,
    ResolvedPath,
    build_protected_paths,
    build_read_roots,
    resolve_for_pull,
    resolve_path,
)
from a2c_smcp.computer.desktop.organize import organize_desktop
from a2c_smcp.computer.identity import identity_store_path
from a2c_smcp.computer.inputs.render import ConfigRender, collect_referenced_input_ids, load_env_file
from a2c_smcp.computer.inputs.resolver import InputNotFoundError, InputResolver
from a2c_smcp.computer.inventory import McpOwnership, McpPluginOwnership, McpServerWithMetadata, McpUserOwnership
from a2c_smcp.computer.mcp_clients.manager import MCPServerManager
from a2c_smcp.computer.mcp_clients.model import (
    MCPServerConfig,
    MCPServerInput,
    MCPServerRuntimeStatus,
)
from a2c_smcp.computer.mcp_clients.oauth_credential_store import (
    InMemoryOAuthCredentialStore,
    OAuthCredentialStore,
)
from a2c_smcp.computer.mcp_clients.oauth_flow import OAuthFlow
from a2c_smcp.computer.mcp_clients.oauth_types import (
    OAuthBeginRequest,
    OAuthCallback,
    OAuthCancellation,
    OAuthError,
    OAuthErrorCode,
    OAuthFlowOutcome,
    OAuthStatus,
)
from a2c_smcp.computer.mcp_clients.skill_enumeration import (
    ClientLifecycleEvent,
    SkillEnumerationStatus,
    SkillResourceEnumeration,
)
from a2c_smcp.computer.settings.installer import migrate_legacy_installs
from a2c_smcp.computer.settings.mcp_config import (
    MCP_CONFIG_FILENAME,
    McpApprovalStatus,
    McpWriteScope,
    McpWriteTargetError,
    ResolvedMcpConfig,
    is_writable_origin,
    mcp_server_status,
    remove_mcp_server,
    resolve_mcp_config,
    security_layer_check,
    trust_layer_check,
    upsert_mcp_server,
)
from a2c_smcp.computer.settings.recovery import (
    BundledServerRecord,
    GovernanceRecoveryReport,
    RegisterBundledServer,
    attach_marketplace_declaration_errors,
    collect_enabled_bundled_servers,
    recover_marketplace_skills,
)
from a2c_smcp.computer.settings.schema import (
    FIELD_LANDING_ROOT,
    FIELD_READ_ROOTS,
    SettingsScope,
    SettingsValidationError,
)
from a2c_smcp.computer.settings.scope import LOCAL_SETTINGS_FILENAME, PROJECT_SETTINGS_FILENAME, TFROBOT_DIRNAME
from a2c_smcp.computer.skills import (
    SOURCE_USER,
    SkillEventDebouncer,
    SkillFileWatcher,
    SkillRegistry,
    SkillResourceView,
    ensure_skill_home,
    resolve_skill_view,
    stage_user_skills,
    user_dropin_root,
)
from a2c_smcp.computer.skills.refresh import (
    SkillMaterializationFailure,
    SkillRefreshResult,
    SkillRefreshScope,
    SkillRefreshStatus,
    SkillServerOutcome,
    SkillServerOutcomeKind,
    SkillServerRefresh,
    build_report,
    sanitize_refresh_message,
    server_outcome_from_enumeration,
    truncate_refresh_message,
    unavailable_result,
)
from a2c_smcp.computer.skills.staging import StageMcpSkillsResult, stage_mcp_skills_ex
from a2c_smcp.computer.types import ToolCallRecord
from a2c_smcp.smcp import A2CSkillRef, Desktop, SMCPTool
from a2c_smcp.types import AttributeValue
from a2c_smcp.utils.bundle_id import is_valid_bundle_id, resolve_bundle_id
from a2c_smcp.utils.cancellation import restores_cancellation
from a2c_smcp.utils.diagnostics import exception_text
from a2c_smcp.utils.env import env_truthy
from a2c_smcp.utils.env_segment import raise_on_env_name_collisions
from a2c_smcp.utils.git_url import redact_git_urls_in_text, sanitize_text_for_diagnostics
from a2c_smcp.utils.logger import get_logger, truncate
from a2c_smcp.utils.window_uri import is_window_uri

logger = get_logger("computer")

# v0.2.1 SKILL 资源 URI scheme 前缀（与 manager.list_skill_resources 过滤一致）
# v0.2.1 SKILL resource URI scheme prefix (consistent with manager.list_skill_resources filter)
_SKILL_URI_PREFIX = "skill://"

# #317：client:get_skills 惰性发现的有界等待。Agent 侧默认 20s（agent/client.py），服务端对
# 非 tool_call 不显式传 timeout（python-socketio 默认 60s）——15s 留出往返余量。
_GET_SKILLS_DISCOVERY_TIMEOUT = 15.0
# #317：同一 client 枚举失败后的惰性重试冷却（永久坏源不得让每次 get_skills 都吃满超时；
# 冷却到期后允许再试一次，lifecycle/通知触发的后台轮次不受此限）。
_SKILL_FAILED_RETRY_COOLDOWN = 30.0


@dataclass(frozen=True)
class _SkillRefreshOutcome:
    """一轮 mcp 源刷新的内部结果。"""

    registered: list[str]
    changed: bool
    # 需发 ``server:update_skills``（changed 或 eager 成功强制通知）；与 changed 分离是因为
    # skill.md §5 要求「连接后的 eager 首装成功」即使集合未变也通知。
    notify: bool = False
    # 本轮实际尝试枚举的来源（含失败）——lazy 超时补发按「被超时轮次覆盖」结算，不误清。
    covered: set[str] = field(default_factory=set)
    # #317 B：公共刷新路径的结构化报告；后台/内部轮次为 None（不承担构建开销）。
    report: SkillRefreshResult | None = None


if TYPE_CHECKING:
    # 仅用于类型检查，避免运行时引入依赖/循环引用
    from prompt_toolkit import PromptSession

    from a2c_smcp.computer.settings.scope import ResolvedSettings, SettingsAxes
    from a2c_smcp.computer.socketio.client import SMCPComputerClient
else:
    # 运行时占位（#226）：纯 core 安装不要求 cli extra。`PromptSession` 只用于类基类
    # `BaseComputer[...]` 与注解求值；真正的 prompt_toolkit 由交互路径惰性导入。
    # Runtime placeholder (#226): a bare-core install must not require the cli extra. The name is
    # only needed for the `BaseComputer[...]` base expression / annotations; the real
    # prompt_toolkit is imported lazily by the interactive paths.
    PromptSession = Any


@dataclass(frozen=True)
class _RawServerEntry:
    """raw 声明 + 渲染上下文（#192 / §5.13）：实际启动从 raw 重解析时须重现挂载时的 §5.11 plugin scope。

    对齐 rust ``RawMcpServerEntry { config, input_scope }``——config 与 scope 是同一期望态的原子项，
    并发 start 不得观察到「新 raw 配旧 scope」。"""

    config: MCPServerConfig
    plugin: str | None
    marketplace: str | None


def _absolute_path(path: Path | str | None) -> Path | None:
    """构造期路径 → 绝对路径（展开 ``~``、相对路径按**构造期** cwd 解析、跟随符号链接）。

    Normalize a constructor-supplied path to absolute (expanduser + resolve at construction).

    ``resolve()`` 默认非严格：文件尚不存在也返回绝对路径（构造期允许「稍后创建」）。

    ``expanduser()`` 在 ``~nosuchuser`` 形态下抛 ``RuntimeError``（本机无该用户），
    ``resolve()`` 可抛 ``OSError``：这类输入**不得**把「flag/settings 缺文件可容错」变成构造器
    裸 traceback（🟡3）。失败时降级为 :meth:`Path.absolute`（仍绝对、不丢拒绝集条目）并记 WARNING。
    ``expanduser`` can raise RuntimeError for unknown users; degrade to ``absolute()`` instead of
    crashing the constructor — the path stays absolute so the rejection set keeps its entry.
    """
    if path is None:
        return None
    raw = Path(path)
    try:
        return raw.expanduser().resolve()
    except (RuntimeError, OSError, ValueError) as exc:
        logger.warning(
            f"路径归一失败，降级为 absolute（保持绝对形态）/ path normalization fell back to absolute: {raw!r}: {exc}",
        )
        return raw.absolute()


@dataclass(frozen=True, slots=True)
class PathAccessPolicy:
    """一次请求的读取授权快照：读根 + 固定拒绝集（v0.5.0 #236 / protocol#65）。

    A per-request snapshot of read authorization: read roots + the fixed rejection set.

    ``Computer.path_access_policy()`` 由**一次** settings 解析同时得出两者，resolve 与
    pull 共用同一快照——避免同请求内 settings 被解析多遍、也避免两次解析之间的不一致
    （如解析途中另一进程改配置）。
    Derived from a single settings parse so resolve/pull never disagree within one request.
    """

    roots: list[ReadRoot]
    protected: ProtectedPaths


class Computer(BaseComputer[PromptSession]):
    def __init__(
        self,
        name: str,
        inputs: set[MCPServerInput] | None = None,
        mcp_servers: set[MCPServerConfig] | None = None,
        auto_connect: bool = True,
        auto_reconnect: bool = True,
        confirm_callback: Callable[[str, str, str, dict], bool] | None = None,
        input_resolver: InputResolver | None = None,
        blob_cache_root: Path | None = None,
        blob_resolvers: dict[str, BlobResolver] | None = None,
        blob_thresholds: BlobThresholds | None = None,
        skill_home: Path | None = None,
        mcp_flag_config: Path | str | None = None,
        flag_settings_path: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        project_root: Path | str | None = None,
    ) -> None:
        """
        初始化 Computer 实例
        Initialize Computer instance

        MCP Server 使用 set 管理配置项。注意基类重写了 __hash__ 并以 name 取哈希，但那**仅是哈希桶**、非身份判定：
        相等性走 Pydantic 全字段 __eq__，同名不同 config 只是碰撞、在 set 中各自共存。Server 唯一身份是
        bundle_id（协议 #18），去重（no-double-open）由 Manager 按 bundle_id 负责。

        The MCP Server configuration is in the form of a dictionary to help users reduce the possibility of duplicate
        configuration, and it is recommended to use the name of the MCP Server as the key to avoid duplicate
        configuration. Of course, if there is a special design that requires the name to be repeated, you can
        customize the dictionary value to avoid this limitation

        Args:
            inputs (set[MCPServerInput] | None): MCP服务器输入项配置集合（以 id 唯一、基于 set 去重）。MCP server input config set.
            mcp_servers (set[MCPServerConfig] | None): MCP服务器配置集合。MCP server config set.
            auto_connect (bool): 是否自动连接。Whether to auto connect.
            auto_reconnect (bool): 是否自动重连。Whether to auto reconnect.
            confirm_callback (Callable[[str, str, str, dict], bool] | None): 工具调用二次确认回调
            blob_cache_root (Path | None): v0.2.1 通用二进制传输缓存根。默认 ``~/.a2c``；
                ``.blobspool/`` 子目录将挂在其下。v0.2.1 milestone 内 #39 接管 SKILL Home 后会
                统一为 SKILL Home 同级。Generic blob-transfer cache root; ``.blobspool/`` lives
                here. To be replaced by SKILL Home sibling once #39 lands.
            blob_resolvers (dict[str, BlobResolver] | None): kind → resolver 映射覆盖；缺省装配
                ``toolspool`` (完整) 与 ``skill`` (#39 占位)。Kind → resolver override; defaults
                wire ``toolspool`` (complete) and ``skill`` (#39 placeholder).
            blob_thresholds (BlobThresholds | None): SKILL / blob 阈值（inline / too_large / chunk_max）；
                缺省经环境变量覆盖。Threshold bundle; defaults honor env overrides.
            skill_home (Path | None): v0.2.1 SKILL Home 根覆盖（测试 / 部署注入）。缺省走
                ``A2C_SKILL_HOME`` → ``$XDG_DATA_HOME/a2c/skills`` → ``~/.a2c/skills`` 解析链。
                mcp 源 ``skill://`` 物化落盘于 ``<home>/mcp/<server>/<skill>/``。
                SKILL Home root override (test/deploy injection); defaults to the env resolution chain.
            mcp_flag_config (Path | None): flag 层 ``mcp.json`` 路径（CLI ``--mcp-config <file>``，含
                ``servers``/``inputs``；优先级**次高、仅低于 policy**，§2.5-3）。与 ``mcp_servers``（embed 层）
                同属**当次 boot 的声明式输入** —— §2.5-5 要求 origin 集「可从当次 boot 的声明式输入重建」，
                Computer 即该 boot 对象，故二者同住于此，经 :meth:`resolve_mcp_declarations` 一并投影。
                The flag-layer mcp.json path (CLI ``--mcp-config``); a boot-declarative input alongside
                ``mcp_servers`` (the embed layer). See :meth:`resolve_mcp_declarations`.
            flag_settings_path (Path | None): flag 层 ``settings.json`` 路径（CLI ``--settings <file>``，
                优先级**次高、仅低于 policy**，§2.5-3）。与 ``mcp_flag_config`` 同为 flag scope **文件对**，
                此前仅在 CLI ``run_mcp_approval`` 路径注入，``_resolve_declared_settings`` 不可见（#167 子问题 3）。
                ``None``（缺省）= 无 flag 层 settings（向后兼容）。
                The flag-layer settings.json path (CLI ``--settings``); paired with ``mcp_flag_config``
                as the flag-scope file pair per §2.5-3. ``None`` = no flag settings (backward compat).
            env (Mapping[str, str] | None): 环境映射注入（#134，对齐 rust-sdk#121 ``with_config_env``）。
                ``None``（缺省）= ``os.environ``（保 CLI 向后兼容）；嵌入式多实例注入 per-instance 映射
                使 XDG / HOME 等配置锚点与 ledger ``skill_home`` 同源，消除 ownership/enablement 归属混源。
                Per-instance env override; ``None`` falls back to ``os.environ`` (backward compat).
            project_root (Path | None): project/local scope 锚定目录（#134，对齐 rust-sdk#121 ``with_config_dir``）。
                ``None``（缺省）= ``os.getcwd()``（保 CLI 向后兼容）；嵌入式多实例注入使 project/local
                层（``.tfrobot/settings.json`` 等）与实例而非宿主进程绑定。
                Per-instance project anchor; ``None`` falls back to ``os.getcwd()`` (backward compat).
        """
        self.name = name
        self.mcp_manager: MCPServerManager | None = None
        self._inputs: set[MCPServerInput] = set(inputs or set())
        # #155：构造期即拒坍缩池。**无条件**检（与是否注入 input_resolver 无关）——注入 resolver 时
        # 下面的 `input_resolver or InputResolver(...)` 会短路掉 resolver 自检，池将带着坍缩存活到
        # 后续任一 CRUD 才炸，且届时报的是与调用无关的既有 id。input_resolver 是**公开构造参数**，
        # 嵌入式宿主是一等消费者，不能只靠「测试才用」兜底。
        raise_on_env_name_collisions({i.id for i in self._inputs})
        # **embed scope 的声明面**（协议 §2.5-3 / §2.5-5，Discussion #32 裁决）：宿主构造入参 = 代码级显式意图。
        # The **embed-scope declaration surface**: the embedded host's constructor args = explicit code-level intent.
        #
        # ⚠️ 勿被历史注释误导：本字段**仅在此处赋值一次、全仓无第二处写入**，CLI 下恒空（`cli/main.py` 传
        # `mcp_servers=set()`，所有 server 走运行期挂载）。#149/#153 据此定性它为「构造期死快照」——那**依然成立**，
        # 指的是「MUST NOT 把它当**运行期活跃集**读」（它对运行期挂载不可见，读它会把「依赖已满足」误判为「未满足」；
        # 运行期权威见 `active_server_configs()` / `mcp_manager.server_configs()`，§2.5-4）。
        # 但 §2.5-5 **新增**要求：把它当 **embed 声明层**参与 resolve（见 `resolve_mcp_declarations`）。二者不矛盾——
        # 它在 CLI 下恒空不是缺陷，而是「CLI 不是嵌入式宿主」的正确表现。
        self._mcp_servers: set[MCPServerConfig] = set(mcp_servers or set())
        # flag 层 mcp.json 路径（`--mcp-config`）：与 `_mcp_servers` 同为当次 boot 的声明式输入（§2.5-5）。
        # **构造期归一到绝对路径**（🔴1）：审批门 origin / 固定拒绝集 / 文件读取三处必须看到同一绝对
        # 路径。相对路径或 ``~`` 直接进拒绝集会被 ``normalize_path`` 判 invalid 后**静默丢弃**，
        # 该文件的凭据内容仍可被 ``resolve`` + ``get_blob`` 读出（``./mcp.json`` + readRoots 含 cwd
        # 即真实场景）。归一点选在构造器：CLI 与嵌入式宿主共用同一入口。
        # Normalize at construction so the approval gate, the rejection set and file reads all see
        # one absolute path; otherwise a relative/`~` flag path is silently dropped from the set.
        self._mcp_flag_config: Path | None = _absolute_path(mcp_flag_config)
        # flag 层 settings.json 路径（`--settings`）：与 `_mcp_flag_config` 同为 flag scope 文件对（#167 子问题 3）。
        self._flag_settings_path: Path | None = _absolute_path(flag_settings_path)
        # #134（对齐 rust-sdk#121）：per-instance env/project_root 注入接缝。None = 进程 ambient（backward compat）。
        # 嵌入式宿主注入使 settings 解析轴（XDG / project cwd）与 ledger（skill_home）同锚点，消除归属混源。
        self._env: Mapping[str, str] | None = env
        # project_root 也必须归一（🔴1 同类）：嵌入式宿主传相对 ``Path("proj")`` 时，
        # ``cwd/.tfrobot`` 会变成相对路径 → 进拒绝集时被 ``normalize_path`` 判 invalid 后静默丢弃，
        # ``.tfrobot/mcp.json``（可含 server 字面量 env/凭据）仍可被 resolve + get_blob 读出。
        # Normalize project_root too: a relative anchor would make `<cwd>/.tfrobot` a relative
        # protected path that normalize_path silently drops.
        self._project_root: Path | None = _absolute_path(project_root)
        # #149：运行期活跃集的**声明面 raw 投影**缓存（bundle_id → raw-with-bundle 未渲染 config）。get_config wire
        # 从此取 body（占位符字面保留、绝不外泄已解析 secret）；SET 仍以 manager 运行期权威为准（见 active_server_configs）。
        # #149: raw (un-rendered) projection of the runtime-active set, keyed by bundle_id — the body source for the
        # client:get_config wire (placeholders kept literal, resolved secrets never leave the Computer). SET = manager authority.
        self._active_raw: dict[str, _RawServerEntry] = {}
        self._auto_connect = auto_connect
        self._auto_reconnect = auto_reconnect
        # #185/#197：capability 轴修订计数（对齐 Rust ``RuntimeStatus.capability_revision``）——两条推进
        # 路径：① clear_oauth 的**实际能力撤回**；② 运行期工具投影的真实变化（tools/list_changed）。均经
        # ``_bump_capability_revision`` 单一出口（config 轴分账见类内 §12 R2 注释）。
        self._capability_revision: int = 0
        # #197：工具投影后台刷新任务句柄 + 在途标脏位。收到 tools/list_changed 时调度——刷新**不得**在 MCP
        # 接收循环内联执行（会话级重入死锁，#127 实证；本 issue 复验 window 刷新内联 RPC 实测挂起）。
        self._tool_refresh_task: asyncio.Task[None] | None = None
        self._tool_refresh_dirty: bool = False
        # #210：资源刷新后台任务句柄 + **按动作**分设的三个脏位。三条路径都含对**同一 MCP 会话**的真实 RPC
        # （list_windows / enumerate_skill_resources（旧式回退 list_skill_resources） / read_resource），
        # 同样不得在接收循环内联执行。
        #   ① ``_windows_list_dirty``   ：window:// 集合比对 → 变则 emit 桌面刷新
        #   ② ``_skills_list_dirty``    ：skill:// 列表通知 → **无条件**全量重刷；wire 通知只认刷新结果的
        #      真实变化（``outcome.notify``），本路径不得额外 mark_dirty（#323）
        #   ③ ``_skills_content_dirty`` ：skill 内容级更新 → **无条件**重物化 + 无条件标脏去抖器
        # ② 与 ③ **不可合并**：③ 必须无条件通知（内容更新没有「集合变化」可比），② 的通知只由 registry
        # 真实变化决定；共用一位会让其中一种通知语义漂移（#323 起两者都无条件重刷，分设只为通知语义）。
        # Resource-refresh background task handle + per-**action** dirty flags (#210); since #323 both ② and
        # ③ restage unconditionally, but keep distinct flags for their notification semantics.
        self._resource_refresh_task: asyncio.Task[None] | None = None
        self._windows_list_dirty: bool = False
        self._skills_list_dirty: bool = False
        self._skills_content_dirty: bool = False
        # #227 / #210（0.4.2 回补）：停机 / boot 失败后禁止再调度资源刷新；重开由 boot_up / 懒挂载显式触发。
        # Closed gate for the resource-refresh worker; reopened by boot_up or a lazy mount.
        self._resource_refresh_closed: bool = False
        # #179：可注入 OAuth 凭据 store（默认进程内；宿主经 with_oauth_credential_store
        # 注入持久化实现做跨进程恢复）。两处 manager 构建点均透传。
        self._oauth_credential_store: OAuthCredentialStore = InMemoryOAuthCredentialStore()
        # #208：Computer 级 MCP 启动并发策略（宿主经 with_mcp_start_concurrency 安装；缺省 None = 保持既有
        # 逐项串行）。**值存于 Computer、门建于 manager**——boot_up 每次新建 manager，故 boot 回滚的
        # aclose()（会关闸）随 manager 一起废弃，重试拿全新门，不会把 Computer 永久关死。
        self._mcp_start_concurrency: int | None = None
        # #208：Input 解析**全局串行锁**——并发启动期间只允许一个交互请求在飞（对齐 rust
        # mcp_input_resolve_lock；协议 §5.13 每次实际启动重解析 Input，交互式 resolver 不得并行
        # 弹多个提示）。锁只覆盖一次 render，**不**覆盖 spawn（提示期间不持任何 manager 锁）。
        self._mcp_input_lock = asyncio.Lock()
        self._confirm_callback = confirm_callback
        # 中文: 按需解析器与渲染器（惰性解析 inputs，保持配置不可变）
        # English: Lazy input resolver and renderer (on-demand inputs, keep config immutable)
        self._input_resolver = input_resolver or InputResolver(self._inputs)
        self._config_render = ConfigRender()
        # 通过 weakref 存储 Socket.IO 客户端，避免与客户端互相强引用导致循环与内存泄露
        # Hold Socket.IO client via weakref to avoid strong reference cycle
        self._socketio_client_ref: weakref.ReferenceType[SMCPComputerClient] | None = None

        # 中文: 工具调用历史（仅保存最近10条），使用 asyncio.Lock 确保跨协程安全
        # English: Tool call history (keep last 10). Protected by asyncio.Lock for cross-coroutine safety
        self._tool_call_history: deque = deque(maxlen=10)
        self._tool_call_history_lock = asyncio.Lock()
        # 中文: 在途工具调用注册表（req_id → 承载 acall_tool 的可取消任务），用于响应 notify:tool_call_cancel（#96）。
        #   _cancelled_req_ids 标记「经 acancel_tool 显式取消」的 req_id，与外层协程自身被取消（连接断开/teardown）区分。
        #   Computer 仅单事件循环，容器读写均在 loop 内协程中发生，无需额外锁。
        # English: In-flight tool-call registry (req_id → cancellable task wrapping acall_tool) for notify:tool_call_cancel (#96).
        #   _cancelled_req_ids marks req_ids explicitly cancelled via acancel_tool, to distinguish from an outer-coroutine
        #   cancellation (connection drop/teardown). Single asyncio loop → no extra lock needed.
        self._inflight_tool_tasks: dict[str, asyncio.Task] = {}
        self._cancelled_req_ids: set[str] = set()
        # 窗口缓存（仅记录满足 WindowURI 的资源 URI，避免无关资源导致刷新）
        # Windows cache (only URIs that conform to WindowURI to avoid irrelevant refresh triggers)
        self._windows_cache: set[str] = set()

        # v0.2.1 SKILL 子系统 / v0.2.1 SKILL subsystem（设计 §5.1，#66）
        # 持有 name → A2CSkillRef 物化索引；SKILL Home 于 boot_up 解析落盘；mcp 源物化结果以 Registry
        # 为唯一真值（#323 起不再维护 URI 集合镜像缓存）。
        # Hold the materialized Registry; SKILL Home resolved at boot_up; Registry is the single source of truth.
        self._skill_registry: SkillRegistry = SkillRegistry()
        self._skill_home_override: Path | None = skill_home
        self._skill_home: Path | None = None

        # #317：mcp 源生命周期发现 / mcp-source lifecycle discovery
        # - 单飞锁 + pending（None = 全量）+ 一次性 drain-to-idle 任务；
        # - discovered token 记 (client, generation)，跨 manager 换代不复用（gen=1 碰撞安全）；
        # - stopped 闸断停机后的调度与 emit（孤儿标记保留）。
        self._skill_refresh_lock: asyncio.Lock = asyncio.Lock()
        self._skill_refresh_pending: set[str] | None = set()
        self._skill_refresh_inflight: set[str] | None = set()
        self._skill_refresh_task: asyncio.Task[None] | None = None
        self._skill_discovered_tokens: dict[str, tuple[object, int]] = {}
        # 失败记录（ENUMERATION_ERROR）：``bid -> ((client, generation), failed_at)``。惰性 get_skills 在
        # 冷却期内不对「同一 client 已失败」重试（避免吃满超时）；lifecycle/通知触发的后台轮次仍会重试，
        # 成功后清除。
        self._skill_refresh_failed_tokens: dict[str, tuple[tuple[object, int], float]] = {}
        # eager 首装强制通知（skill.md §5：连接后成功枚举即 MUST 发，即使集合未变）。
        self._skill_force_notify: set[str] = set()
        # lazy 超时后待补发 notify 的来源集（轮次 covered 命中时才结算并清除）。
        self._skill_notify_on_complete: set[str] = set()
        self._skill_refresh_stopped: bool = False

        # v0.2.1 事件触发链（S14，#67，设计 §8）：多源 SKILL 变更 → 去抖器标脏 → 缓存失效 + 单次 emit。
        # user 源 DropIn 文件 watcher 递归监控 <home>/user/（#116 起仅 home 单根；workdir 维度已下沉 MCP 服务）。
        # The debouncer coalesces multi-source SKILL changes into a single emit; the file watcher feeds user-source changes.
        self._skill_debouncer: SkillEventDebouncer = SkillEventDebouncer(
            self._emit_update_skills_now,
            invalidate=self._invalidate_user_skills,
        )
        self._skill_watcher: SkillFileWatcher | None = None
        # 原生 Observer 不支持的 FS（网络挂载 / overlayfs）可经此环境变量切 PollingObserver 兜底。
        self._skill_watch_polling: bool = env_truthy("A2C_SKILL_WATCH_POLLING")

        # v0.2.1 通用二进制传输基础设施 / v0.2.1 generic blob-transfer infrastructure
        # 协议依据 / Protocol: blob-transfer.md；设计 / Design: §4.3 / §4.4
        self._blob_cache_root: Path = (blob_cache_root or Path.home() / ".a2c").expanduser().resolve()
        self._blob_cache_root.mkdir(parents=True, exist_ok=True)
        self._toolspool_store: ToolspoolBlobStore = ToolspoolBlobStore(self._blob_cache_root)
        # 默认 resolver 装配：toolspool 完整、skill 经 Registry + 沙箱重跑回源（#66 接管占位）
        # Default resolver wiring: toolspool complete; skill re-runs Registry + sandbox (replaces #39 placeholder)
        default_resolvers: dict[str, BlobResolver] = {
            "toolspool": ToolspoolBlobResolver(self._toolspool_store),
            "skill": SkillBlobResolver(self._skill_registry),
        }
        if blob_resolvers is not None:
            default_resolvers.update(blob_resolvers)
        self._blob_resolvers: dict[str, BlobResolver] = default_resolvers
        self._blob_thresholds: BlobThresholds = blob_thresholds or default_thresholds()
        # v0.4.0 #196：client:put_blob 上行会话 store + landingRoot（lazy；见 landing_root / blob_upload_store）
        self._blob_upload_store: BlobUploadStore | None = None
        self._landing_root: Path | None = None
        # v0.5.0 #236 / protocol#65：client:resolve_path 的授权读根**不缓存**（见 read_roots —
        # settings 与 root realpath 都必须每请求现算；缓存会让换指向后的旧目标被放行）。
        # Read roots are intentionally not cached: both settings and each root's realpath must be
        # current per request, otherwise a retargeted root symlink keeps the old target readable.
        self._blob_upload_lock = threading.Lock()

    # 工具调用历史类型已抽取到 a2c_smcp/computer/types.py 的 ToolCallRecord 供多处复用
    # The tool call record type is extracted to ToolCallRecord for reuse across modules

    @property
    def socketio_client(self) -> Optional["SMCPComputerClient"]:
        """
        获取当前绑定的 Socket.IO AsyncClient，如果已被销毁则返回 None。
        Get the currently bound Socket.IO AsyncClient; returns None if GC'ed.
        """
        return self._socketio_client_ref() if self._socketio_client_ref is not None else None

    # ------------------------
    # Socket.IO 客户端引用（weakref）/ Weak reference to Socket.IO client
    # ------------------------
    @socketio_client.setter
    def socketio_client(self, client: Optional["SMCPComputerClient"]) -> None:
        """
        设置（或清空）当前绑定的 Socket.IO AsyncClient 引用（以 weakref 方式存储）。
        Set (or clear) the bound Socket.IO AsyncClient reference (stored as weakref).

        Args:
            client (AsyncClient | None): 要绑定的客户端，None 表示清空。
        """
        self._socketio_client_ref = weakref.ref(client) if client is not None else None

    # ------------------------
    # 通用二进制传输 / Generic blob transfer (v0.2.1)
    # ------------------------
    @property
    def blob_resolvers(self) -> dict[str, BlobResolver]:
        """``kind → BlobResolver`` 派发表（``client:get_blob`` handler 使用）.

        Kind-to-resolver dispatch table consumed by the ``client:get_blob`` handler.
        """
        return self._blob_resolvers

    @property
    def blob_thresholds(self) -> BlobThresholds:
        """SKILL / blob 阈值（inline budget / too_large cap / chunk max）.

        Thresholds for inline budget, too-large cap, and chunk max bytes.
        """
        return self._blob_thresholds

    @property
    def toolspool_store(self) -> ToolspoolBlobStore:
        """``.blobspool`` 内容寻址暂存（``tool_call`` 二进制旁路铸造时写入）.

        Content-addressed ``.blobspool`` store; written when minting tool_call binary sideband.
        """
        return self._toolspool_store

    @property
    def landing_root(self) -> Path | None:
        """``client:put_blob`` 落盘根（v0.4.0 #196，settings 键 ``landingRoot``，config-first）。

        从 settings resolve 取 ``landingRoot``（绝对路径，仅受信 scope 可设——project 供给已被
        ``TRUSTED_SCOPE_ONLY_FIELDS`` 过滤）。**已配置时进程内缓存**（运行期改值需重启 Computer，
        部署决策，协议不向 Agent 暴露 root 位置）；未配置时不缓存（每次重查，允许事后落盘配置
        热启用——:attr:`blob_upload_store` 对 ``None`` root 同样不缓存，二者语义对齐）。
        未配置 → ``None`` → ``client:put_blob`` 一律 ``4019 forbidden``（fail-closed，零字节落盘）。
        Cached once resolved-and-set; unset re-queries (hot-enable friendly). ``None`` → fail-closed.
        """
        if self._landing_root is None:
            raw = self._resolve_declared_settings().settings.get("landingRoot")
            if isinstance(raw, str) and raw:
                self._landing_root = Path(raw).expanduser()
        return self._landing_root

    @property
    def blob_upload_store(self) -> BlobUploadStore:
        """``client:put_blob`` 上传会话表（双检锁 lazy 构造；v0.4.0 #196）。

        **已配置 landing root 后进程内单例**（会话状态只在 store 内存里，替换实例即丢会话；
        async 事件并发首访由 :attr:`_blob_upload_lock` 双检锁串行化）。**未配置时不缓存**：
        ``None``-root store 拒绝一切上传（4019 forbidden）、不可能持有任何会话，重建零代价——
        与 :attr:`landing_root` 的「未配置热启用」语义对齐（先 forbidden 后补配置可即时生效）。
        Singleton once a landing root is resolved; ``None``-root stores are never cached.
        """
        store = self._blob_upload_store
        if store is not None:
            return store
        with self._blob_upload_lock:
            if self._blob_upload_store is None:
                candidate = BlobUploadStore(self.landing_root, self._blob_thresholds)
                if candidate.landing_root is None:
                    return candidate  # 未配置：不缓存（与 landing_root 热启用语义对齐）
                self._blob_upload_store = candidate
            return self._blob_upload_store

    # ------------------------
    # 按路径读取 / Read-by-path (v0.5.0 #236 / protocol#65)
    # ------------------------
    @property
    def read_roots(self) -> list[ReadRoot]:
        """``client:resolve_path`` 的授权读根（settings 键 ``readRoots``）。

        Authorized read roots for ``client:resolve_path`` (settings key ``readRoots``).

        协议依据 / Protocol: ``security.md`` §读取通道安全；``blob-transfer.md`` §生产者三：按路径读取.
        **默认空 = 不可读（fail-closed）**；仅受信 scope 可设（project 供给已在
        :data:`~a2c_smcp.computer.settings.schema.TRUSTED_SCOPE_ONLY_FIELDS` 被整字段剔除），
        跨 scope 按数组语义**拼接去重**（授权只增不减）。

        **无缓存，每次请求重建（授权边界 MUST 反映当前状态）**：
        - settings 可能被**另一进程**改写（``a2c-computer settings set``），运行期 Computer 收不到通知；
        - 每个 root 的 realpath 形态必须反映**当前文件系统状态**——缓存编号会把「root 符号链接
          换指向」后的旧目标无限期放行（拉取期按旧 real 围栏通过）。
        成本 = 每请求读 2–4 个小 JSON + 每个 root 一次 realpath；root 通常 1–3 个，可忽略。
        No cache: both the settings *and* each root's realpath must be current at every request
        (another process may rewrite settings; a root symlink may be retargeted). Cost is a few
        small reads + one realpath per root.

        非法的单项（``build_read_roots`` 静默丢弃）与 realpath 失败的根在此记 WARNING；
        逐项配置诊断另经 settings 校验错误通道呈现。
        """
        return self._compile_read_roots(self._resolve_declared_settings())

    def _compile_read_roots(self, resolved: "ResolvedSettings") -> list[ReadRoot]:
        """把已解析 settings 的 ``readRoots`` 编译为双形态根（含诊断日志）。"""
        raw = resolved.settings.get(FIELD_READ_ROOTS)
        if not isinstance(raw, list) or not raw:
            return []
        items = [item for item in raw if isinstance(item, str)]
        compiled = build_read_roots(items)
        for root in compiled:
            if root.real is None:
                logger.warning(
                    f"readRoots 根 {root.configured!r} 的 realpath 解析失败，仅保留配置形态 / "
                    f"realpath failed for read root {root.configured!r}; configured form kept only",
                )
        if len(compiled) < len(raw):
            logger.warning(
                f"readRoots 有 {len(raw) - len(compiled)} 项无法编译为规范路径（非法项已忽略）/ "
                f"{len(raw) - len(compiled)} readRoots item(s) dropped as invalid",
            )
        return compiled

    def protected_paths(self) -> ProtectedPaths:
        """固定拒绝集：即便位于 ``readRoots`` 内也拒绝的 SDK 自管位置（每次现算）。

        Fixed rejection set: SDK-managed locations refused even inside ``readRoots``.

        协议依据 / Protocol: ``blob-transfer.md`` §固定拒绝集；``security.md`` §读取通道安全（零凭证传播）.
        默认集（SDK config / state 目录，覆盖 settings / ``computer-id`` / input 值缓存）由
        :func:`~a2c_smcp.computer.blob.path_resolver.build_protected_paths` 计算；本方法只注入
        **接线层已知的额外位置**：
          - ``--settings``（flag 层 settings.json）
          - ``--mcp-config``（flag 层 mcp.json——**可含 server 字面量 env / 凭据**，用户 readRoots
            覆盖其目录时必须仍拒绝；隔离审查 🔴1）
          - 工作目录治理目录 ``.tfrobot`` **及其中的具体文件**（``settings.json`` /
            ``settings.local.json`` / ``mcp.json``，存在即加——硬链接防护靠文件身份，见实现注释）
          - SKILL Home、blob 缓存根
        ``landing_root`` 单独传入以获得 ``.part`` 规则。

        每次现算（不缓存）：``landing_root`` 热启用、``.tfrobot`` 随 cwd 变化、文件身份
        (``dev``/``ino``) 需反映当前文件系统状态.
        Recomputed per call: landing root may be hot-enabled, and file identities must be current.
        """
        return self._build_protected_paths(self._resolve_declared_settings())

    def _build_protected_paths(self, resolved: "ResolvedSettings") -> ProtectedPaths:
        """由已解析 settings 构造拒绝集（``landing_root`` 取自同一份视图，避免二次解析）。"""
        extra: list[str] = [str(self._blob_cache_root), str(self.skill_home)]
        # #235 / protocol#64（blob-transfer.md §固定拒绝集）：``computer-id`` 的**实际使用位置**必须在拒绝集。
        # 默认集按 ambient config dir 构造；注入 env（尤其仅 HOME、XDG 未设）时实际路径可能完全不同 ⇒
        # 目录（路径前缀）+ 文件（硬链接文件身份）双保险。每次现算，随实例 env 变化。
        # The identity's actual location is injected explicitly; the default set only covers the
        # ambient config dir, which diverges when env is injected (HOME-only, XDG unset).
        identity_path = identity_store_path(self._resolve_env())
        extra.extend([str(identity_path.parent), str(identity_path)])
        if self._flag_settings_path is not None:
            extra.append(str(self._flag_settings_path))
        if self._mcp_flag_config is not None:
            # flag 层 mcp.json：可含 server 字面量 env / 凭据（🔴1）
            extra.append(str(self._mcp_flag_config))
        # project/local 治理目录随 cwd 走（#116 单 cwd 锚点）；与 resolve_settings 同源回退.
        cwd = self._resolve_cwd() or Path(os.getcwd())
        governance_dir = cwd / TFROBOT_DIRNAME
        extra.append(str(governance_dir))
        # 具体文件一并注入（隔离审查 🟡5）：硬链接到 ``.tfrobot/mcp.json`` 时**路径前缀失效**
        # （链接在 readRoot 内、目标路径不同），只有**文件身份**（``dev``/``ino``）能挡；而目录
        # 条目的 inode 与被链文件不同 ⇒ 只注入目录挡不住。存在即加（不存在时路径前缀仍是唯一
        # 防线，且每次现算，文件一创建即被覆盖）。
        # Inject the concrete files too: for a hard link only file identity (dev/ino) can block it,
        # and the directory's own inode differs from the linked file's.
        for governance_name in (PROJECT_SETTINGS_FILENAME, LOCAL_SETTINGS_FILENAME, MCP_CONFIG_FILENAME):
            candidate = governance_dir / governance_name
            if candidate.exists():
                extra.append(str(candidate))
        # ``.part`` 规则必须对准**实际写入根**：``blob_upload_store`` 用的是 :attr:`landing_root`
        # （已配置时进程内缓存）。若这里改读「最新 settings」，运行期改值后保护罩与写入根错位——
        # 旧 root 下的 ``.part`` 反而不再被拒（🟡4）。已缓存 → 用缓存值；未缓存 → 用同一份
        # ``resolved`` 视图（存储将来也读最新值，二者一致且不额外解析）。
        # Align the `.part` rule with the *actual* write root used by blob_upload_store.
        if self._landing_root is not None:
            landing: str | None = str(self._landing_root)
        else:
            raw_landing = resolved.settings.get(FIELD_LANDING_ROOT)
            landing = raw_landing if isinstance(raw_landing, str) and raw_landing else None
        return build_protected_paths(
            extra_paths=extra,
            landing_root=landing,
            env=self._resolve_env(),
        )

    def path_access_policy(self) -> "PathAccessPolicy":
        """一次 settings 解析同时得出 (读根, 固定拒绝集)，供 resolve / pull 共用。

        Parse settings **once** and derive both the read roots and the rejection set.

        授权边界每次请求现读（见 :attr:`read_roots`）；本方法把「一次请求 = 一次解析」固化，
        避免 resolve 守卫与管线各解析一遍、以及每个 get_blob 块解析两遍。

        ⚠️ 成本 / Cost（follow-up 观察项，非缺陷）：每个 ``get_blob`` 块触发**一次**完整 settings
        解析（user/project/local/flag/policy 各一文件 + policy 环境探测；Windows 上注册表查询更贵）
        加上每个 read root 一次 realpath。大文件多块拉取时这是 O(chunks) 次小文件读。
        **不得**用「进程内长期缓存」优化——拉取期必须反映当前授权与文件系统状态（撤权 / root
        换指向即时生效）。后续若成为热点，只能加**带 mtime 键**（settings 文件 mtime + 每个 root
        的 realpath）的短命缓存，且 mtime/realpath 仍需每请求重算。
        One full settings parse per chunk is intentional (authorization and realpath must be current).
        Any future optimization MUST key on settings-file mtimes + fresh realpaths, never a long-lived
        cache.
        """
        resolved = self._resolve_declared_settings()
        roots = self._compile_read_roots(resolved)
        if not roots:
            # 未授权：短路掉拒绝集构造——它会 ``ensure_skill_home()``（mkdir）并 stat 约 8 条路径，
            # 与「空 readRoots 时不触碰**目标路径**（不 lstat/open）」的语义冲突（🟡7）——注意
            # 授权视图本身必然读 settings 文件，这是判定的前提，不在此列。
            # 空拒绝集对调用方无差别：
            # 空 roots 在 path core 第 2 步即 forbidden，绝不会走到拒绝集判定。
            # Short-circuit: an empty rejection set is equivalent here because empty roots already
            # mean `forbidden` at path core step 2 — and building it would mkdir skill home + stat.
            return PathAccessPolicy(roots=[], protected=ProtectedPaths())
        return PathAccessPolicy(roots=roots, protected=self._build_protected_paths(resolved))

    def resolve_read_path(self, path: str, *, policy: PathAccessPolicy | None = None) -> ResolvedPath:
        """按协议九步管线解析一个本地路径并**现铸** ``blob_handle``（v0.5.0 #236）。

        Run the protocol's nine-step pipeline and mint a ``blob_handle``.

        协议依据 / Protocol: ``blob-transfer.md`` §Computer 处理流程；``error-handling.md`` §4020.
        顺序 MUST：``normalize_path``（``..`` 词法先消解）→ ``readRoots`` 空 / 词法围栏（不访问文件
        系统）→ 非严格 realpath 围栏 → 固定拒绝集 → ``lstat`` 类型预检 → 非阻塞打开 + ``fstat`` →
        同一句柄 stat / sha256 → 铸造句柄。**越界判定先于存在性探测**，故 ``readRoots`` 之外的路径
        一律 ``forbidden``、不泄露存在性。

        Args:
            path: Agent 给出的 Computer 本地绝对路径（原生或 canonical ``/C:/...`` 形态）.
            policy: 本请求的授权快照（``None`` = 现算一次）；接线层应传入，确保与调用方
                的「空 readRoots 守卫」用**同一份**授权视图.

        Returns:
            ResolvedPath: ``canonical_path`` / ``blob_handle`` / ``mime_type`` / ``total_size`` /
                ``sha256`` / ``mtime``（epoch ms）.

        Raises:
            PathResolveError: ``reason`` ∈ ``invalid_path`` / ``forbidden`` / ``not_found`` /
                ``not_a_file``（接线层映射为 ``4020`` 扁平 ErrorPayload）.
        """
        snapshot = policy or self.path_access_policy()
        return resolve_path(path, snapshot.roots, protected=snapshot.protected)

    def pull_path_blob(self, handle_payload: Mapping[str, Any], *, policy: PathAccessPolicy | None = None) -> PathPullResult:
        """``client:get_blob`` 解析 ``kind=path`` 句柄：按**当前**授权与文件系统状态复核。

        Revalidate a ``kind=path`` handle at pull time against the *current* authorization.

        协议依据 / Protocol: ``blob-transfer.md`` §Computer 处理流程（拉取期复核）；§生产者三.
        重跑围栏 / 固定拒绝集 / 权限校验并按**当前** ``readRoots`` 判定：越界或撤权 →
        ``BlobHandleForbiddenError``；删除 / 非普通文件 / stat 键不符（已改写）→
        ``BlobHandleGoneError``；句柄结构非法 → ``BlobHandleInvalidError``（接线层统一映射 ``4018``）。
        ``sha256`` / ``total_size`` 取句柄内值、**不重算**；字节从**复核时的同一打开句柄**读取。

        ⚠️ 返回值持有已打开的文件句柄——调用方 **MUST** 在 ``finally`` 中 :meth:`PathPullResult.close`，
        否则 fd 泄漏（GC 兜底不足以应对高频拉取）。
        The returned object owns an open handle; callers MUST ``close()`` it in ``finally``.

        Args:
            handle_payload: ``decode_blob_handle`` 得到的 ``kind=path`` 载荷.
            policy: 本请求的授权快照（``None`` = 现算一次；接线层传一次，避免每块重复解析）.

        Returns:
            PathPullResult: 复核通过的元数据 + :meth:`~PathPullResult.slice` 惰性读取能力.
        """
        snapshot = policy or self.path_access_policy()
        return resolve_for_pull(handle_payload, snapshot.roots, protected=snapshot.protected)

    def mint_toolspool_handle(self, payload: bytes, mime: str) -> str:
        """铸造 ``kind=toolspool`` 不透明句柄并写盘 / Mint an opaque ``kind=toolspool`` handle.

        ``tool_call`` 返回的超内联预算二进制 content item 通过此入口写入 ``.blobspool``，
        返回的 handle 走 ``_meta.a2c_blob_handle`` 旁路交付 Agent（#40 接入）.
        Tool_call binary items that exceed the inline budget go through this entry, are written
        into ``.blobspool``, and the returned handle ships via ``_meta.a2c_blob_handle`` (#40).

        防御纵深 / Defense in depth (协议 ``blob-transfer.md`` §3 + 设计 §4.4):
            协议要求 too_large 在**铸造期**决断（不铸句柄、零字节传输；DoS 防御）。本入口即铸造期，
            ``len(payload) > thresholds.too_large_cap`` → 抛 :class:`BlobTooLargeError`，**不写盘**。
            上游 (#40) 应在其上再做内联预算 / 文本 vs 二进制路由判定；此处是兜底防御层。
            Protocol mandates too_large decided at minting time (no handle, zero bytes — DoS guard).
            This entry is that minting point; ``len(payload) > too_large_cap`` raises BlobTooLargeError
            **without writing to disk**. Upstream (#40) handles inline-budget routing; this is the
            fallback defense layer.

        Args:
            payload: 解码后的原始字节内容（**不是** base64）.
            mime: 内容 MIME（如 ``image/png``）.

        Returns:
            不透明 ``blob_handle`` 字符串.

        Raises:
            BlobTooLargeError: ``len(payload) > thresholds.too_large_cap`` —— 拒绝铸造，不写盘。
        """
        # 局部导入避免顶层循环：handle 编码 / Local import to avoid top-level cycles
        from a2c_smcp.computer.blob import encode_toolspool_handle

        size = len(payload)
        cap = self._blob_thresholds.too_large_cap
        if size > cap:
            raise BlobTooLargeError(size=size, cap=cap)
        cid = self._toolspool_store.put(payload, mime)
        return encode_toolspool_handle(cid=cid, mime=mime)

    # ── #134 per-instance env/cwd 注入接缝（对齐 rust-sdk#121） ──────────────

    @property
    def env(self) -> Mapping[str, str] | None:
        """per-instance env 注入（``None`` = ambient ``os.environ``），**只读视图**。

        v0.5.0（protocol#64）：Computer 身份持久化必须跟随**本实例**的 env（与 settings / mcp.json
        同一 XDG 锚点），否则同进程两台注入不同 env 的 Computer 会共读同一身份文件（SDK 自造克隆）。
        返回 ``MappingProxyType`` 只读副本：调用方不得就地改写实例注入的 env。
        Read-only view over the injected env; callers must not mutate it in place.
        """
        return MappingProxyType(self._env) if self._env is not None else None

    def _resolve_env(self) -> Mapping[str, str] | None:
        """注入 env（``None`` = 延迟回退 ``os.environ``，保 CLI 向后兼容）。委托公开只读视图。"""
        return self.env

    def _resolve_cwd(self) -> Path | None:
        """注入 project_root（``None`` = 延迟回退 ``os.getcwd()``，保 CLI 向后兼容）。"""
        return self._project_root

    # ── boot ───────────────────────────────────────────────────────────────

    @restores_cancellation
    async def boot_up(self, *, session: PromptSession | None = None) -> None:
        """启动计算机；boot 失败 / 取消时回收资源刷新与已启动的 client（#227 / #211）。

        外层统一负责生命周期回收：先作废旧一代资源刷新（禁止晚到通知复活任务），再重建去抖器；
        ``_boot_up`` 抛错（含取消）时关闭资源刷新、watcher、去抖器并 aclose manager，保 retry-safe。
        """
        await self._close_resource_refresh()
        await self._skill_debouncer.aclose()
        self._open_resource_refresh()
        try:
            await self._boot_up(session=session)
        except BaseException:
            await self._close_resource_refresh()
            if self._skill_watcher is not None:
                self._skill_watcher.stop()
                self._skill_watcher = None
            await self._skill_debouncer.aclose()
            if self.mcp_manager is not None:
                await self.mcp_manager.aclose()
            raise

    async def _boot_up(self, *, session: PromptSession | None = None) -> None:
        """
        启动计算机，初始化 MCP 服务器管理器。
        Boot up the computer and initialize the MCP server manager.

        #211：``@restores_cancellation`` —— 内部 ``manager.ainitialize`` 会经过 client 状态机，其
        ``process_context`` 按设计吞掉外部取消；装饰器在收尾处还原信号（见
        :mod:`a2c_smcp.utils.cancellation`）。

        #192 / §5.13：boot 只做 **raw 声明形状校验 + 登记**，**不解析 input 值**（对齐 rust PR#190——input
        值与 command 不在 boot 解析，其结构化错误从下一次实际 start/restart surface）。auto-connect server
        的实际启动经 manager materializer 从 raw 重解析；重解析失败（如 Missing input）发生在 ainitialize
        中途 → 回滚已启动 client 后上抛（#173 retry-safe 保持：无残留 manager/task/transport，补值后同实例重试成功）。
        """
        # #317：重启同一实例时重置技能刷新状态（上一轮的 stopped/pending/discovered/task 不得泄漏）。
        self._skill_refresh_stopped = False
        self._skill_refresh_pending = set()
        self._skill_refresh_inflight = set()
        self._skill_discovered_tokens.clear()
        self._skill_refresh_failed_tokens.clear()
        self._skill_force_notify.clear()
        self._skill_notify_on_complete.clear()
        previous_refresh = self._skill_refresh_task
        self._skill_refresh_task = None
        if previous_refresh is not None and not previous_refresh.done():
            previous_refresh.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await previous_refresh

        self.mcp_manager = self._new_manager()
        # #165 Gap A：读取 settings 用于嵌入模式下 embed server 的安全层判定。
        # _resolve_declared_settings 不依赖 _skill_home，在 boot 早期安全调用；容错：读不到则空。
        try:
            declared_st = self._resolve_declared_settings()
            boot_settings = declared_st.settings
        except Exception:
            logger.debug("boot_up: settings unavailable for security layer check, all embed servers pass")
            boot_settings = {}
        # #149：boot 重建运行期活跃集 → 先重置 raw 投影缓存，逐条登记（setdefault=first-wins，与 ainitialize
        # no-double-open 同序：同 bundle_id 保配置顺序首个）。
        self._active_raw.clear()
        raw_servers: list[MCPServerConfig] = []
        for server_cfg in self._mcp_servers:
            try:
                raw_cfg = self._validate_raw_shape(server_cfg)
            except Exception as e:
                # #289 终审 🔴：ValidationError 的 str/追溯会回显 input_value（raw 配置可含字面凭据）→ 只报字段/条数。
                if isinstance(e, ValidationError):
                    logger.error("配置校验失败: %s - %s", getattr(server_cfg, "name", "unknown"), exception_text(e))
                else:
                    logger.error(f"配置校验失败: {getattr(server_cfg, 'name', 'unknown')} - {e}", exc_info=True)
                # 形状非法：无法派生 bundle_id 身份 → **跳过挂载**（不连坐上抛，对齐旧「非 InputResolution
                # 渲染错误容错」精神；解析类错误推迟到实际启动 surface）。
                continue
            # #165 Gap A：embed server 经全门判定（trusted_origin=True ⇒ Gate 4 ENABLED，Gate 1-3 仍判）。
            # 被安全层拒绝的 server 不挂载（不进 raw_servers、不进 _active_raw）。
            bid = resolve_bundle_id(raw_cfg)
            if mcp_server_status(bid, settings=boot_settings, trusted_origin=True) is McpApprovalStatus.DISABLED:
                logger.warning(
                    "boot_up: embed server %r (bundle_id=%r) denied by policy — not mounted",
                    getattr(raw_cfg, "name", "unknown"),
                    bid,
                )
                continue
            raw_servers.append(raw_cfg)
            self._active_raw.setdefault(bid, _RawServerEntry(config=raw_cfg, plugin=None, marketplace=None))

        try:
            await self.mcp_manager.ainitialize(raw_servers)
        except Exception as e:
            # §5.13：auto-connect 的实际启动在 ainitialize 内 materialize——失败（Missing/InvalidSelection/
            # 连接错误等）时回滚已启动 client，保 #173 retry-safe（下次 boot 重建 manager，无残留）。
            # #289 终审 🔴：被渲染/校验脱敏的 ValidationError 在此**下游**不得再以 exc_info 原样记录。
            if isinstance(e, ValidationError):
                logger.error(
                    "boot 初始化失败，回滚已启动 client / boot init failed, rolling back started clients: %s",
                    exception_text(e),
                )
            else:
                logger.error(
                    "boot 初始化失败，回滚已启动 client / boot init failed, rolling back started clients",
                    exc_info=True,
                )
            await self.mcp_manager.aclose()
            raise

        # v0.2.1 SKILL 子系统启动初始化（设计 §5.1，#66）：解析 SKILL Home → 治理启动恢复（#117）→
        # 物化 mcp 源 skill:// → 填充 Registry。失败隔离：记 ERROR、**不**阻断 Computer 启动
        # （skill.md §1.5：SKILL 通道对部分失败健壮）。
        # SKILL subsystem boot init: resolve Home → governance recovery (#117) → materialize mcp-source
        # skills into the Registry. Failure-isolated: log ERROR, never block Computer boot.
        try:
            self._skill_home = self._resolve_skill_home()
        except Exception as e:  # pragma: no cover — 防御性兜底
            logger.error(f"SKILL Home 解析失败（不阻断 Computer 启动）/ SKILL Home resolve failed (non-blocking): {e}", exc_info=True)

        # #117/#123 治理启动恢复（协议 v0.3.0 §4.8.1，rust reconcile_governance 同位）：先跑 v0.2.x → v0.3.0
        # 一次性迁移（账本存量 → installedPlugins + enabledPlugins=true，保住升级前活跃态；标记键幂等），
        # 再从安装意图恢复活跃（installed ∧ enabled）plugin 的 bundled SKILL。**skills-only**——bundled MCP
        # server 不在 boot 拉进程（#93 client owns MCP config），client 经 reconcile_governance(hooks)
        # 显式重挂（设计 Y）。One-time legacy migration, then intent-driven skills-only recovery.
        if self._skill_home is not None:
            try:
                migrated = migrate_legacy_installs(self._skill_home, env=self._resolve_env())
                if migrated:
                    logger.info("v0.3.0 governance migration: %d legacy install(s) migrated to installedPlugins", len(migrated))
            except Exception as e:  # pragma: no cover — 失败隔离：迁移失败不阻断启动（下次 boot 重试）
                logger.warning(f"v0.3.0 治理迁移失败（不阻断启动）/ governance migration failed (non-blocking): {e}")
            try:
                recovery_report = await self.reconcile_governance()
                # #287 / #293：声明源冲突与非法声明都是**诊断**信号（不降级、不阻断），也纳入汇总条件——
                # 否则「零恢复 + 有冲突/有非法声明」的启动会静默无输出，而它恰恰是最需要被看见的情形。
                if (
                    recovery_report.restored_skills
                    or recovery_report.failed_marketplaces
                    or recovery_report.marketplace_source_conflicts
                    or recovery_report.marketplace_declaration_errors
                ):
                    logger.info(
                        "governance recovery: %d skills restored, %d plugins, %d marketplaces degraded, "
                        "%d declared-source conflicts, %d marketplace declaration errors",
                        len(recovery_report.restored_skills),
                        len(recovery_report.restored_plugins),
                        len(recovery_report.failed_marketplaces),
                        len(recovery_report.marketplace_source_conflicts),
                        len(recovery_report.marketplace_declaration_errors),
                    )
            except Exception as e:  # pragma: no cover — 防御性兜底（recovery 内部已各自降级）
                logger.error(f"治理启动恢复失败（不阻断启动）/ governance recovery failed (non-blocking): {e}", exc_info=True)

        try:
            await self._restage_mcp_skills()
        except Exception as e:  # pragma: no cover — 防御性兜底，正常路径已在内部各自降级
            logger.error(f"SKILL 子系统启动初始化失败（不阻断 Computer 启动）/ SKILL boot init failed (non-blocking): {e}", exc_info=True)

        # v0.2.1 user 源 DropIn 就地发现 + 文件 watcher（S14，#67，设计 §8.3）：启动时全量扫 user 源 →
        # 注册；启动递归 watcher 监控 user/ + 各登记 workdir/.tfrobot/skills/，SKILL.md 变更经去抖器触发 emit。
        # 失败隔离：记 ERROR、**不**阻断 Computer 启动。
        # User-source in-place discovery + file watcher: initial full scan + start recursive watcher (failure-isolated).
        try:
            if self._skill_home is not None:
                await self._invalidate_user_skills()  # 初次全量发现 user 源 / initial full user-source discovery
                self._start_skill_watcher()
        except Exception as e:  # pragma: no cover — 防御性兜底
            logger.error(f"user 源 DropIn 发现 / watcher 启动失败（不阻断启动）/ user DropIn boot failed: {e}", exc_info=True)

    def _resolve_skill_home(self) -> Path:
        """解析并创建 SKILL Home（0o700 防御性写）/ Resolve & create SKILL Home。

        显式注入 ``skill_home`` 时经 ``A2C_SKILL_HOME`` 覆盖；否则走默认 env 解析链
        （``A2C_SKILL_HOME`` → ``$XDG_DATA_HOME/a2c/skills`` → ``~/.a2c/skills``）。
        """
        if self._skill_home_override is not None:
            return ensure_skill_home({"A2C_SKILL_HOME": str(self._skill_home_override)})
        return ensure_skill_home()

    async def _on_manager_change(
        self,
        message: RequestResponder[types.ServerRequest, types.ClientResult] | types.ServerNotification | Exception,
    ) -> None:
        """
        MCP 变化通知回调（``MCPServerManager`` 的 ``message_handler``）。

        **#210 硬约束：本方法由 MCP ``ClientSession`` 接收循环内联 await，其中不得 await 任何对同一会话的
        请求**（响应只能由正阻塞的接收循环读取 → 自阻塞，传参即永久失能：后续通知收不到、工具调用一并挂起）。
        三条含真实 RPC 的刷新路径（工具投影 / 资源集合 / SKILL 内容）一律经**后台任务**调度；仅 Socket.IO
        emit（异会话）保持内联。详见 :meth:`_schedule_tool_projection_refresh` 与 :meth:`_schedule_resource_refresh`。

        Dispatch MCP change notifications. This callback runs **inline inside the MCP receive loop**, so it must
        never await a same-session request; all RPC-bearing refreshes are scheduled onto background tasks.
        """
        if isinstance(getattr(message, "root", None), ToolListChangedNotification):
            # #197：能力轴推进**先于** Socket.IO 早退（本地状态先行，与 clear_oauth 的既定姿态一致）——
            # 未加入 office 不代表本地 capability_revision 应停滞。刷新经后台任务执行：本回调运行在 MCP
            # 接收循环内，其中 await 任何对**同一会话**的请求都会自阻塞（#127 会话级重入死锁）。
            self._schedule_tool_projection_refresh()
            client = self.socketio_client
            if client is None:
                logger.debug("Socket.IO 客户端不存在或已释放，忽略更新上报")
                return
            try:
                # 直接通过事件常量发送（工具列表更新）
                # Directly emit tool list update event
                await client.emit_update_tool_list()
            except Exception as e:  # pragma: no cover
                logger.error(f"上报工具变更失败: {e}", exc_info=True)
        elif isinstance(getattr(message, "root", None), ResourceListChangedNotification):
            # #210：window:// 与 skill:// 两条路径的刷新都含**对同一会话的真实 RPC**，必须离开接收循环。
            # 本地状态先行（对齐 #197 tools 路径姿态）：未加入 office 也更新窗口缓存 / 重物化 SKILL，
            # emit 由各自的 client 守卫兜住 —— 否则未入房间期间 MCP 推的 skill:// 永不进 Registry，
            # 入房后 client:get_skills 会拿到陈旧集合。
            # Both refresh paths carry same-session RPCs; local state advances regardless of Office membership.
            self._schedule_resource_refresh(windows_list=True, skills_list=True)
        elif isinstance(getattr(message, "root", None), ResourceUpdatedNotification):
            # 资源内容更新按 scheme 分流：window:// → 桌面刷新；skill:// → 重物化并上报 SKILL 更新。
            # Resource content updated, dispatched by scheme: window:// → desktop; skill:// → restage skills.
            uri = getattr(getattr(getattr(message, "root", None), "params", None), "uri", None)
            uri_str = str(uri) if uri is not None else ""
            if uri is not None and is_window_uri(uri_str):
                # 窗口内容更新无本地状态可更，仅需 Socket.IO emit（异会话、无 RPC）→ 保持内联。
                client = self.socketio_client
                if client is None:
                    logger.debug("Socket.IO 客户端不存在或已释放，忽略资源更新上报")
                    return
                try:
                    await client.emit_refresh_desktop()
                except Exception as e:  # pragma: no cover
                    logger.error(f"上报桌面刷新失败: {e}")
            elif uri_str.startswith(_SKILL_URI_PREFIX):
                # #210：重物化含真实 RPC（enumerate_skill_resources（旧式回退 list_skill_resources）
                # + 每子资源 read_resource）→ 后台调度。
                # **不比对集合**（内容级更新时 URI 集合不变），故走独立的 content 动作，见 :meth:`_schedule_resource_refresh`。
                self._schedule_resource_refresh(skills_content=True)
            else:
                logger.debug("收到资源更新但非 window/skill scheme，放行 / Non-window/skill resource updated, ignore")
        else:
            logger.warning(f"收到未处理的变化类型: {truncate(message)}，当前版本仅处理工具列表变化")

    def _schedule_tool_projection_refresh(self) -> None:
        """调度一次工具投影后台刷新（#197）：变更侧只标脏，刷新在 MCP 接收循环**之外**执行。

        为何必须离开接收循环 / Why it must leave the receive loop: 本调度点由 :meth:`_on_manager_change`
        触发，而该回调在 MCP ``ClientSession`` 接收循环内被**内联** await —— 在那里 await ``list_tools``
        （对同一会话）会自阻塞，接收循环永远读不到自己的响应（#127 会话级重入死锁；#197 复验：window 刷新
        的内联 RPC 实测使连通话一并挂起）。

        在途合并 / Coalescing: 已有在途刷新时仅置标脏位，由在途任务结算后**补跑一轮** —— 既不丢通知，
        也不并发多轮 RPC。
        """
        if self.mcp_manager is None:
            logger.debug("MCP 管理器不存在（未 boot），忽略工具投影刷新调度")
            return
        if self._tool_refresh_task is not None and not self._tool_refresh_task.done():
            self._tool_refresh_dirty = True  # 在途 → 标脏，结算后补跑（不得丢弃）
            return
        self._tool_refresh_dirty = False
        self._tool_refresh_task = asyncio.create_task(self._arefresh_tool_projection())

    async def _arefresh_tool_projection(self) -> None:
        """后台刷新工具投影，并在**真实变化**时推进 capability 轴（#197）。

        ``manager.arefresh_tools()`` 的返回值即「投影是否变化」（含 schema 的全字段比对，失败 bundle 已在
        manager 侧对称剔除），**仅其为真时** bump —— 重复通知而投影未变不得产生虚假 revision（对齐 Rust
        PR #199 的阴性对照）。

        刷新失败（RPC / 连接错误）视为**本轮不可判定**：记 ERROR、不推进、不冒泡 —— 不确定即不推进，
        宁可漏报一次也不虚增能力版本。失败轮在途期间若到达过新通知，照常补跑一轮（v0.5.0 审查 Y9）。
        """
        assert self.mcp_manager is not None  # 由 _schedule_tool_projection_refresh 前置守卫
        manager = self.mcp_manager  # 捕获引用：结算期间 shutdown 可能已把属性置 None
        while True:
            try:
                await self._arefresh_tools_and_bump(manager)
            except Exception as e:
                logger.error(f"工具投影刷新失败，本轮不推进能力轴: {e}", exc_info=True)
                # 审查 Y9：失败轮不得吞掉「本轮在途期间」到达的通知——有新通知就补跑（它们要求的是一次
                # 失败之后的真读）；没有则结束，持续失败 + 无新通知时不自旋。
                if not self._tool_refresh_dirty:
                    return
                self._tool_refresh_dirty = False
                continue
            if not self._tool_refresh_dirty:
                return
            self._tool_refresh_dirty = False  # 在途期间到达过通知 → 补跑一轮

    async def _arefresh_tools_and_bump(self, manager: MCPServerManager) -> None:
        """强制刷新工具投影，投影**真实变化**即推进 capability 轴——**唯一**消费 ``arefresh_tools()`` 返回值的出口。

        v0.5.0 跨节点审查 🔴1：manager 的变化判据是「新投影 vs 上次**提交**的投影」，任何一次强制刷新提交了新投影，
        该变化就**只**体现在这一次的返回值里——丢掉它，后续刷新比对得 False，revision 永久少推进一次。
        故 ``client:get_tools`` 服务前的刷新（#127）与 ``tools/list_changed`` 后台刷新（#197）必须共用本出口，
        不得再直接 ``await manager.arefresh_tools()`` 而忽略返回值。

        / Single consumer of ``arefresh_tools()``'s change flag: a forced refresh that commits a new projection
        reports the change exactly once, so every caller must route through here or the revision is lost.
        """
        if await manager.arefresh_tools():
            self._bump_capability_revision()

    def _open_resource_refresh(self) -> None:
        """重开通知生命周期（boot / 停机后懒挂载）——重建已被 ``shutdown`` 关闭的去抖器 / Reopen worker lifecycle."""
        if self._resource_refresh_closed:
            self._skill_debouncer = SkillEventDebouncer(
                self._emit_update_skills_now,
                invalidate=self._invalidate_user_skills,
            )
            self._resource_refresh_closed = False

    async def _close_resource_refresh(self) -> None:
        """禁止新投递并回收在途资源刷新；可重复调用 / Reject late events and await cancellation."""
        self._resource_refresh_closed = True
        self._windows_list_dirty = self._skills_list_dirty = self._skills_content_dirty = False
        task = self._resource_refresh_task
        self._resource_refresh_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _schedule_resource_refresh(
        self,
        *,
        windows_list: bool = False,
        skills_list: bool = False,
        skills_content: bool = False,
    ) -> None:
        """调度一次资源刷新后台任务（#210）：变更侧只标脏，刷新在 MCP 接收循环**之外**执行。

        为何必须离开接收循环 / Why it must leave the receive loop: 本调度点由 :meth:`_on_manager_change`
        触发，而该回调在 MCP ``ClientSession`` 接收循环内被**内联** await —— 在那里 await
        ``list_windows`` / ``enumerate_skill_resources``（旧式回退 ``list_skill_resources``） /
        ``read_resource``（均对同一会话）会自阻塞：响应只能由正阻塞的接收循环读取，接收循环永远读不到
        （#127 会话级重入死锁；#210 实测该 server 永久失能、连通话一并挂起）。

        三个按**动作**分设的开关 / Per-action switches: ``windows_list`` 走 window:// 集合比对、
        ``skills_list`` 走 skill:// 列表通知的**无条件**全量重刷、``skills_content`` 走**无条件**重物化。
        #323：list_changed 只是失效提示，不做集合比较（全局 URI 并集是 source-blind 的，会漏掉
        「另一来源仍持同一 URI」的移除/重装）；技能通知一律由 ``_restage_mcp_skills`` 的
        ``outcome.notify`` 按 registry 真实变化决定，**不得**在本路径额外标脏。

        合并规则 / Coalescing: 已有在途任务时仅置脏位，由在途轮次结算后**补跑一轮**（既不丢通知，也不并发
        多轮 RPC）；``skills_content`` 与 ``skills_list`` 都触发同一种无条件重刷，同轮同时标脏时内容路径
        吃掉列表路径即可（补跑轮按最新状态重枚举，不丢最后一次变更）。
        """
        if self._resource_refresh_closed or self.mcp_manager is None:
            logger.debug("MCP 管理器不存在（未 boot/已停机），忽略资源刷新调度")
            return
        self._windows_list_dirty |= windows_list
        self._skills_list_dirty |= skills_list
        self._skills_content_dirty |= skills_content
        if self._resource_refresh_task is not None and not self._resource_refresh_task.done():
            return  # 在途 → 标脏已生效，结算后补跑（不得丢弃）
        self._resource_refresh_task = asyncio.create_task(self._arefresh_resources())

    async def _arefresh_resources(self) -> None:
        """后台消费资源刷新（#210）：一轮内先 window 后 skill；结算后若又被标脏则补跑一轮。

        失败策略 / Failure policy: 本轮任一步抛异常即记 ERROR 并**结束整轮**（不冒泡到接收循环）—— 与
        #197 的 ``_arefresh_tool_projection`` 同姿态（不确定即不做，不在半途状态上继续）。v0.5.0 审查 Y9：
        本轮的动作位**还回**脏位（否则失败轮的工作永久丢失）；本轮在途期间若有新通知则补跑一轮，否则留待
        下一次通知连带重做——持续失败且无新通知时不自旋。

        锁不变量 / Lock invariant: 资源路径**刻意**只走 manager 的不取锁 API（``list_windows`` /
        ``enumerate_skill_resources``（旧式回退 ``list_skill_resources``） / ``read_resource`` 仅做
        ``_active_clients`` 快照），而工具路径走
        ``arefresh_tools``（#222 起：自取 ``tool_refresh_lock`` → 状态锁两段，``list_tools`` 在锁外）、
        ``manager.aclose()`` 取状态锁 —— 两者没有共同的持锁窗口，两个后台任务因此**没有锁边**，可安全并发。
        **禁止**把本方法改走持锁的 manager API：「统一」会让资源 RPC 落进状态锁，正是 #222 刚移除的反模式。
        """
        while True:
            windows_list = self._windows_list_dirty
            skills_content = self._skills_content_dirty
            skills_list = self._skills_list_dirty
            self._windows_list_dirty = False
            self._skills_content_dirty = False
            self._skills_list_dirty = False
            try:
                if windows_list:
                    await self._on_resource_list_changed_windows()
                if skills_content:
                    await self._on_skill_resource_updated()  # ③ 无条件重物化（内容级更新）
                elif skills_list:
                    await self._on_resource_list_changed_skills()  # ② 无条件全量重刷（通知由刷新结果门控）
            except Exception as e:
                logger.error(f"资源刷新失败，本轮跳过: {e}", exc_info=True)
                # 审查 Y9：脏位在尝试**之前**已清，失败轮的工作若不还回去就永久丢失（下一次通知只会带来它
                # 自己的那一位）。先记下「本轮在途期间有无新通知」，再把本轮的位 OR 回去：有新通知 → 补跑
                # （连同本轮工作一并重试）；无 → 结束，留待下一次通知触发，持续失败时不自旋。
                arrived = self._windows_list_dirty or self._skills_content_dirty or self._skills_list_dirty
                self._windows_list_dirty |= windows_list
                self._skills_content_dirty |= skills_content
                self._skills_list_dirty |= skills_list
                if not arrived:
                    return
                continue
            if not (self._windows_list_dirty or self._skills_content_dirty or self._skills_list_dirty):
                return

    async def _on_resource_list_changed_windows(self) -> None:
        """window:// 集合变化 → 比对缓存 → 触发桌面刷新（行为同 v0.2 既有逻辑，原样抽取）。

        #210：本方法由资源刷新**后台任务**调用（其采集含对同一 MCP 会话的真实 RPC，不得在接收循环内联）。
        emit 目标在此处**重读** ``socketio_client``（weakref）而非由调用方传入强引用 —— 与既有的
        :meth:`_emit_update_skills_now` 同形，保住「Computer 不持有客户端」的 weakref 语义；无客户端则仅
        跳过上报（本地缓存照常推进，见 :meth:`_schedule_resource_refresh`）。

        window:// set changed → compare cache → trigger desktop refresh (behavior-neutral extraction).
        """
        try:
            new_windows = await self._acollect_window_uris()
        except Exception as e:  # pragma: no cover
            logger.error(f"收集窗口资源失败，跳过刷新: {e}", exc_info=True)
            return

        if new_windows != self._windows_cache:
            added = sorted(new_windows - self._windows_cache)
            removed = sorted(self._windows_cache - new_windows)
            logger.info(
                "WindowURI 列表发生变化，将触发桌面刷新 | Window list changed, refreshing desktop. "
                f"added={len(added)}, removed={len(removed)}",
            )
            if added:
                logger.debug(f"新增窗口: {added}")
            if removed:
                logger.debug(f"移除窗口: {removed}")
            self._windows_cache = new_windows
            client = self.socketio_client  # 重读 weakref（不捕获强引用）；本地缓存已提交，无客户端仅跳过上报
            if client is None:
                logger.debug("无 Socket.IO 客户端，跳过桌面刷新上报 / no client, skip desktop refresh report")
                return
            try:
                await client.emit_refresh_desktop()
            except Exception as e:  # pragma: no cover
                logger.error(f"上报桌面刷新失败: {e}", exc_info=True)
        else:
            # 打印关键信息帮助开发者判断策略是否需要更新
            logger.info(
                "收到 ResourceListChangedNotification 但 WindowURI 未变化，跳过刷新 / "
                "Resource list changed but WindowURI set unchanged, skip refresh",
            )

    async def _on_resource_list_changed_skills(self) -> None:
        """skill:// 列表通知 → **无条件**全量重刷 mcp 源；wire 通知由刷新结果门控（#323）。

        ``ResourceListChanged`` 只是**失效提示**（skill.md §5/§8.1），不是集合真值来源；移除权威是
        「成功完成的全量列表」。旧实现用全局 ``skill://`` URI 并集（source-blind、根/子资源口径不一）
        做短路：两个 server 共享同一 URI 时，单个 source 的移除/重新声明不改变并集 → 不重刷 →
        陈旧残留或静默缺项。本路径不得再做集合比较。

        ``server:update_skills`` 只由 :meth:`_restage_mcp_skills` 的结算（registry 真实变化 / eager
        force / lazy 超时补发）触发——正常路径**不得**额外 ``mark_dirty``（否则无变化通知会变成 wire
        噪声）；异常路径按 registry revision 兜底（与 :meth:`_askill_refresh_loop` 的 🟡7 同口径）。
        List change is only an invalidation hint: restage unconditionally; the wire notify stays gated by the
        registry's actual change. No set comparison here — a global URI union is source-blind.
        """
        revision_before = self._skill_registry.revision
        try:
            await self._restage_mcp_skills()
        except Exception as e:
            logger.error(f"SKILL 重物化失败: {e}", exc_info=True)
            # 异常轮可能已产生**部分** registry 变更（staging 中途异常）→ 补发通知，与后台 loop 同口径。
            if self._skill_registry.revision != revision_before and not self._skill_refresh_stopped:
                self._skill_debouncer.mark_dirty()

    async def _on_skill_resource_updated(self) -> None:
        """skill:// 资源内容更新 → 重物化 + 去抖器标脏（不比较集合，降低延迟，仿 window ResourceUpdated）。

        单 SKILL 增量物化的 server 归属无法仅从 URI 推断，故走全量重物化（正确优先；增量为后续优化）。
        skill:// content updated → restage + debouncer.mark_dirty (no set compare, lower latency).
        """
        try:
            await self._restage_mcp_skills()
            self._skill_debouncer.mark_dirty()
        except Exception as e:  # pragma: no cover
            logger.error(f"SKILL 内容更新重物化/标脏失败: {e}", exc_info=True)

    async def _acollect_window_uris(self) -> set[str]:
        """
        收集当前所有 MCP Server 的 WindowURI 集合（去重）。
        Collect deduplicated set of WindowURIs across all active MCP servers.

        Returns:
            set[str]: WindowURI 集合
        """
        if not self.mcp_manager:
            return set()
        pairs = await self.mcp_manager.list_windows()
        # 仅保留符合 WindowURI 协议的资源
        return {str(res.uri) for _srv, res in pairs if is_window_uri(str(res.uri))}

    async def _restage_mcp_skills(self, bundle_id: str | None = None) -> list[str]:
        """
        物化 mcp 源 ``skill://`` → 注册进 :class:`SkillRegistry` / Materialize & register mcp-source skills。

        #317 / skill.md §5 最终语义：只有**成功完成的全量列表**参与对账——缺席 → **移除**
        （``unregister``，含已孤儿条目；重连不恢复）；枚举失败/能力缺失 → 保留既有 refs；
        孤儿只由确认断开触发（不在此处理）。SKILL Home 未就绪 / 无 manager → 空列表。

        #317：方法保持旧签名/调用形状（boot、ResourceListChanged 与既有测试锚点），内部收敛到统一单飞入口
        ——per-source 权威对账 + 代际守卫 + 枚举失败保留。管理锁由本方法自取。
        #323：``ResourceListChanged`` 路径每次通知都调用本入口（无集合比较）；wire 通知由
        :meth:`_settle_skill_refresh_notifications` **统一结算**——``outcome.notify``（registry 真实变化 /
        eager force）与 lazy 超时补发（§4.4）同一规则，集合未变的轮次不产生 ``server:update_skills``。
        外部轮（本方法）必须自己结算：惰性等待超时后由本轮回补发，否则 ``_skill_notify_on_complete``
        永远无人结算（要求该轮覆盖这些来源）。

        Args:
            bundle_id: 若提供仅重物化该 server（单 server 重枚举）；否则全部活跃 server + 移除对账。

        Returns:
            list[str]: 本轮成功注册（或刷新）的 SKILL name 列表。
        """
        if not self.mcp_manager or self._skill_home is None:
            return []
        scopes = {bundle_id} if bundle_id is not None else None
        outcome = await self._run_skill_refresh(scopes)
        # 不变量（#323）：从 `_run_skill_refresh` 释放单飞锁到本结算之间**不得引入 await**——等待该锁
        # 的惰性调用者（`_await_skill_refresh_lock`）依赖「外部轮先结算、其获锁流程后运行」的时序，
        # 否则 `_skill_notify_on_complete` 的覆盖结算可能晚于等待者返回（见该方法的 docstring）。
        self._settle_skill_refresh_notifications(outcome)
        return outcome.registered

    async def _run_skill_refresh(
        self, scopes: set[str] | None, *, want_report: bool = False
    ) -> "_SkillRefreshOutcome":
        """取单飞锁 → 登记 inflight → 执行一轮 → 恢复 inflight（唯一锁/代际样板）。

        ``_restage_mcp_skills``（外部/通知路径）与后台 loop 共用本方法，避免两处守卫漂移。
        ``want_report``（#317 B）仅公共刷新 API 传 True：轮内构建结构化报告并吞掉整轮异常
        （降级为 PARTIAL_SUCCESS / ALL_SERVERS_FAILED）；内部轮次保持原样抛出，由后台 loop 重排。
        """
        async with self._skill_refresh_lock:
            previous = self._skill_refresh_inflight
            self._skill_refresh_inflight = scopes
            try:
                return await self._arefresh_mcp_skills_locked(scopes, want_report=want_report)
            finally:
                self._skill_refresh_inflight = previous

    def _mcp_ref_snapshot(self, scopes: set[str] | None) -> dict[str, tuple[A2CSkillRef, bool]]:
        """mcp refs 快照（含孤儿；按**精确** source 限定作用域）——#317 B 异常降级报告用。"""
        sources = None if scopes is None else {f"mcp:{bid}" for bid in scopes}
        snapshot: dict[str, tuple[A2CSkillRef, bool]] = {}
        for ref, orphaned in self._skill_registry.all_refs():
            source = str(ref.get("source", "") or "")
            if not source.startswith("mcp:"):
                continue
            if sources is not None and source not in sources:
                continue
            snapshot[str(ref.get("name", ""))] = (ref, orphaned)
        return snapshot

    def _diff_mcp_snapshots(
        self,
        before: Mapping[str, tuple[A2CSkillRef, bool]],
        after: Mapping[str, tuple[A2CSkillRef, bool]],
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        """rust 同款差分（新活跃 / ref 变化且活跃 / 移除 / 活跃→孤儿 / 孤儿→活跃恢复）。

        仅异常降级报告用。``recovered``（孤儿→活跃）单独返回：staging 语义下恢复也算本轮注册，
        异常路径必须把「技能已重新可见」计入 ``changed``（否则漏发 ``server:update_skills``）。
        """
        registered: list[str] = []
        removed: list[str] = []
        orphaned: list[str] = []
        recovered: list[str] = []
        for name, (ref, is_orphan) in after.items():
            previous = before.get(name)
            if previous is None:
                if not is_orphan:
                    registered.append(name)
                continue
            old_ref, old_orphan = previous
            if ref != old_ref and not is_orphan:
                registered.append(name)
            if is_orphan and not old_orphan:
                orphaned.append(name)
            if old_orphan and not is_orphan:
                recovered.append(name)
        removed = [name for name in before if name not in after]
        return sorted(registered), sorted(removed), sorted(orphaned), sorted(recovered)

    def _active_mcp_skill_count(self, scopes: set[str] | None) -> int:
        """作用域内活跃（非孤儿）mcp refs 数——报告 status 的活跃集合判据。"""
        sources = None if scopes is None else {f"mcp:{bid}" for bid in scopes}
        count = 0
        for ref in self._skill_registry.active_refs():
            source = str(ref.get("source", "") or "")
            if source.startswith("mcp:") and (sources is None or source in sources):
                count += 1
        return count

    def _probe_usable_client(self, manager: object, bundle_id: str) -> tuple[bool | None, bool]:
        """探测 manager 的 ``has_usable_client`` 面 / Probe the manager's usability surface.

        Returns:
            ``(usable, probe_error)``：
            - ``usable`` True/False：探针给出明确结论；
            - ``usable`` None：manager **无该面**，或该面是 async（无法同步判定）；
            - ``probe_error`` True：探针抛异常或是 async 面——与「无该面」分开，调用方须**保守跳过**
              孤儿标记（不得把探针故障/不可判定当成确认断开）。
        """
        checker = getattr(manager, "has_usable_client", None)
        if not callable(checker):
            return None, False
        try:
            result = checker(bundle_id)
        except Exception as exc:
            logger.warning(
                "has_usable_client probe failed for bundle_id=%r; skip orphan decision: %s",
                bundle_id,
                sanitize_refresh_message(exception_text(exc)),
            )
            return None, True
        if inspect.isawaitable(result):
            # 第三方 manager 的 async 探针：不得 ``bool(coroutine)``（恒真且会留下未 await 警告）。
            if inspect.iscoroutine(result):
                result.close()
            logger.warning(
                "has_usable_client is async for bundle_id=%r; skip orphan decision", bundle_id
            )
            return None, True
        return bool(result), False

    def _manager_usable_client_state(self, manager: object, bundle_id: str) -> bool | None:
        """三态可用性探针：True/False；无该面、async 面或探针异常 → None（不得据此判 INACTIVE）。"""
        usable, _probe_error = self._probe_usable_client(manager, bundle_id)
        return usable

    async def _arefresh_mcp_skills_locked(
        self,
        scopes: set[str] | None,
        *,
        listing: SkillResourceEnumeration | None = None,
        want_report: bool = False,
    ) -> "_SkillRefreshOutcome":
        """执行一轮 mcp 源发现/对账（调用方须持 ``_skill_refresh_lock``）。

        - 只有 ``OK``（成功完成的全量列表）参与 present/absent：缺席 → **移除**（unregister，含已孤儿
          条目）；``UNSUPPORTED_CAPABILITY`` / ``ENUMERATION_ERROR`` / ``CLIENT_UNAVAILABLE`` 均不是
          成功列表 → **保留**既有 refs。
        - ``source_guard``：物化前与每个注册前复核「同一 client + 同代 generation + 可用」；失配丢弃。
        - 失败根（``failed_by_source`` / ``failed_uris``）对应的既有 ref 保留（瞬时物化失败不误删）。
        - 成功来源记 discovered token；同 client 死亡（token 匹配）的不可用来源标孤儿（兜底漏回调）。
        - ``want_report``（#317 B）：构建公共结构化报告；scoped 且确认不可用 → 不枚举、标孤儿即返回；
          整轮异常降级为 PARTIAL_SUCCESS / ALL_SERVERS_FAILED 报告（内部轮次仍抛出）。
        """
        manager = self.mcp_manager
        home = self._skill_home
        scope = SkillRefreshScope.ALL if scopes is None else SkillRefreshScope.BUNDLE
        scoped_bundle = None if scopes is None else next(iter(scopes), None)
        if want_report and self._skill_refresh_stopped:
            return _SkillRefreshOutcome(
                registered=[],
                changed=False,
                report=unavailable_result(scope, bundle_id=scoped_bundle, error="computer is stopped"),
            )
        if manager is None or home is None:
            return _SkillRefreshOutcome(
                registered=[],
                changed=False,
                report=(
                    unavailable_result(
                        scope,
                        bundle_id=scoped_bundle,
                        error="MCP manager or SKILL home is not ready",
                    )
                    if want_report
                    else None
                ),
            )
        revision_before = self._skill_registry.revision
        before = self._mcp_ref_snapshot(scopes) if want_report else {}
        # 本轮显式记账（#317 B）：异常降级路径也复用，避免把并发生命周期回调的翻转误归因给刷新。
        forced = False
        superseded_bids: set[str] = set()
        removed_by_source: dict[str, list[str]] = {}
        orphaned_by_source: dict[str, list[str]] = {}
        legacy_orphaned: list[str] = []

        # #317 B：定向刷新一个**确认不可用**的 source → 不枚举，按精确 source 标孤儿（rust 同款）。
        # 三态探针：旧式 manager 无 has_usable_client 面 → None，退回正常枚举，绝不误孤儿。
        if (
            want_report
            and scopes is not None
            and len(scopes) == 1
            and scoped_bundle is not None
            and self._manager_usable_client_state(manager, scoped_bundle) is False
        ):
            flipped = self._orphan_mcp_source(scoped_bundle)
            self._skill_discovered_tokens.pop(scoped_bundle, None)
            self._skill_refresh_failed_tokens.pop(scoped_bundle, None)
            self._skill_force_notify.discard(scoped_bundle)
            self._skill_notify_on_complete.discard(scoped_bundle)
            changed = self._skill_registry.revision != revision_before
            row = SkillServerRefresh(
                bundle_id=scoped_bundle,
                outcome=SkillServerOutcome(SkillServerOutcomeKind.INACTIVE),
                skills_orphaned=tuple(sorted(flipped)),
            )
            inactive_report = build_report(
                scope=scope,
                bundle_id=scoped_bundle,
                servers=[row],
                active_skill_count=self._active_mcp_skill_count(scopes),
                registry_changed=changed,
            )
            return _SkillRefreshOutcome(
                registered=[], changed=changed, notify=changed, covered=set(), report=inactive_report
            )

        active_listing: SkillResourceEnumeration | None = None
        try:
            if listing is None:
                if scopes is not None and len(scopes) == 1:
                    active_listing = await SkillResourceEnumeration.from_manager(manager, next(iter(scopes)))
                else:
                    active_listing = await SkillResourceEnumeration.from_manager(manager)
            else:
                active_listing = listing

            def _guard(bid: str) -> bool:
                # manager 换代（attach/boot）→ 本轮所有代际结论作废，不得回写/复活。
                if self.mcp_manager is not manager:
                    return False
                token = active_listing.tokens.get(bid)
                if token is None:
                    # 旧式回退 / 未知来源（无 token）：保持旧行为，不做代际判断。
                    return True
                return manager.skill_source_token(bid) == token

            result = await stage_mcp_skills_ex(
                manager, self._skill_registry, home, listing=active_listing, source_guard=_guard
            )

            if not active_listing.detailed:
                # 旧式 duck-typed manager：保留传统全量对账（scoped 旧语义 = 不对账）。
                if scopes is None and self.mcp_manager is manager:
                    legacy_orphaned = self._reconcile_orphans(
                        set(result.registered), lambda s: s.startswith("mcp:")
                    )
            else:
                for bid in active_listing.authoritative:
                    if not _guard(bid):
                        superseded_bids.add(bid)
                        continue
                    present = set(result.registered_by_source.get(bid, ()))
                    source_prefix = f"mcp:{bid}"
                    # B：优先用 per-source 失败 URI（同 URI 跨 server 时不误保护）；旧式结果兜底 flat 集合。
                    failed_uris = {uri for uri, _message in result.failed_by_source.get(bid, ())}
                    if not result.failed_by_source:
                        failed_uris = set(result.failed_uris)
                    if failed_uris:
                        # 单技能物化失败 → 保留其既有条目（active 或 orphan 皆保留，不误删）。
                        for ref, _orphaned in self._skill_registry.all_refs():
                            if (
                                ref.get("source") == source_prefix
                                and str(ref.get("uri", "")) in failed_uris
                            ):
                                present.add(str(ref.get("name", "")))

                    def _source_pred(source: str, _bid: str = bid) -> bool:
                        return source == f"mcp:{_bid}"

                    for name in self._skill_registry.all_names_for_source(_source_pred):
                        if name not in present and self._skill_registry.unregister(name):
                            # skill.md §5：成功完成的全量列表中缺席 → **移除**（不保留孤儿态；
                            # 重连不恢复，必须重新出现在成功列表才重装）。含已孤儿条目。
                            removed_by_source.setdefault(bid, []).append(name)
                    if bid in self._skill_force_notify:
                        # eager 首装成功：即使集合未变也 MUST 发 server:update_skills。
                        forced = True
                        self._skill_force_notify.discard(bid)
                for bid, source_state in active_listing.sources.items():
                    token = active_listing.tokens.get(bid)
                    if source_state.status is SkillEnumerationStatus.OK:
                        if token is not None and _guard(bid):
                            self._skill_discovered_tokens[bid] = token
                            self._skill_refresh_failed_tokens.pop(bid, None)
                        else:
                            self._skill_discovered_tokens.pop(bid, None)
                            # 无 token（旧式/第三方 detailed manager）不做代际判断：staging 已按
                            # ``_guard`` 成功注册，不得误报 SUPERSEDED。
                            if token is not None:
                                superseded_bids.add(bid)
                        continue
                    if source_state.status is SkillEnumerationStatus.CLIENT_UNAVAILABLE:
                        # 同一 client（快照 token 与 discovered 相同）已不可用且没收到状态回调 → 兜底标孤儿。
                        self._skill_refresh_failed_tokens.pop(bid, None)
                        if token is not None and self._skill_discovered_tokens.get(bid) == token:
                            flipped = self._orphan_mcp_source(bid)
                            if flipped:
                                orphaned_by_source.setdefault(bid, []).extend(flipped)
                        self._skill_discovered_tokens.pop(bid, None)
                        continue
                    # UNSUPPORTED_CAPABILITY / ENUMERATION_ERROR：**均不是成功列表** → 保留既有 refs，
                    # 不移除、不标孤儿（skill.md §5「枚举失败（连接存活）」）。记失败 token 供惰性冷却；
                    # lifecycle/通知触发的后台轮次仍会重试。
                    if token is not None:
                        self._skill_refresh_failed_tokens[bid] = (
                            token,
                            asyncio.get_running_loop().time(),
                        )
                    self._skill_discovered_tokens.pop(bid, None)

            # #323 fail-closed：staging 在「换入 + 回滚双失败」时已立即 unregister 该 name（不再回到
            # present 对账），单独并入 removed 记账，保证结构化报告的 skills_removed 不遗漏它。
            for bid, dropped in result.dropped_by_source.items():
                removed_by_source.setdefault(bid, []).extend(dropped)

            changed = self._skill_registry.revision != revision_before
            report: SkillRefreshResult | None = None
            if want_report:
                if active_listing.detailed:
                    report = self._build_mcp_skill_report(
                        manager=manager,
                        scopes=scopes,
                        listing=active_listing,
                        result=result,
                        revision_before=revision_before,
                        superseded_bids=superseded_bids,
                        removed_by_source=removed_by_source,
                        orphaned_by_source=orphaned_by_source,
                    )
                else:
                    report = self._build_legacy_skill_report(
                        manager=manager,
                        scopes=scopes,
                        listing=active_listing,
                        result=result,
                        revision_before=revision_before,
                        orphaned=legacy_orphaned,
                        removed_by_source=removed_by_source,
                    )
            return _SkillRefreshOutcome(
                registered=result.registered,
                changed=changed,
                notify=changed or forced,
                covered=set(active_listing.sources),
                report=report,
            )
        except Exception as e:
            if not want_report:
                # 内部轮次保持原样抛出：后台 loop 依此把失败 scope 并回 pending（Y9）。
                raise
            # #263：`exc_info=True` 的 traceback 无法脱敏 → 先脱敏（exception_text）再附净化后的
            # traceback 文本。logger 自身不得再展开原始 traceback。
            logger.error(
                "MCP 源 SKILL 刷新轮失败 / skill refresh round failed: %s\n%s",
                sanitize_refresh_message(exception_text(e)),
                sanitize_text_for_diagnostics(
                    redact_git_urls_in_text(
                        "".join(traceback.format_exception(type(e), e, e.__traceback__))
                    )
                ),
            )
            after = self._mcp_ref_snapshot(scopes)
            # 部分注册/复活/变更用快照差分补（staging 中途异常时没有 StageMcpSkillsResult 可读）；
            # 移除/孤儿只认本轮显式记账——并发生命周期回调的翻转不得归因给这次刷新。
            registered, _removed_diff, _orphaned_diff, recovered = self._diff_mcp_snapshots(before, after)
            removed = sorted(name for names in removed_by_source.values() for name in names)
            orphaned = sorted(name for names in orphaned_by_source.values() for name in names)
            # 孤儿→活跃恢复也是真实变更（技能重新可见），必须计入 changed 触发 update_skills。
            changed = bool(registered or removed or orphaned or recovered)
            if self.mcp_manager is not manager:
                status = SkillRefreshStatus.SUPERSEDED
            elif changed:
                status = SkillRefreshStatus.PARTIAL_SUCCESS
            else:
                status = SkillRefreshStatus.ALL_SERVERS_FAILED
            return _SkillRefreshOutcome(
                registered=[],
                changed=changed,
                notify=changed,
                covered=set(active_listing.sources) if active_listing is not None else set(),
                report=SkillRefreshResult(
                    scope=scope,
                    bundle_id=scoped_bundle,
                    status=status,
                    skills_registered=tuple(sorted(set(registered) | set(recovered))),
                    skills_removed=tuple(removed),
                    skills_orphaned=tuple(orphaned),
                    registry_changed=changed,
                    error=sanitize_refresh_message(exception_text(e)),
                ),
            )

    def _build_mcp_skill_report(
        self,
        *,
        manager: object,
        scopes: set[str] | None,
        listing: SkillResourceEnumeration,
        result: StageMcpSkillsResult,
        revision_before: int,
        superseded_bids: set[str],
        removed_by_source: Mapping[str, list[str]],
        orphaned_by_source: Mapping[str, list[str]],
    ) -> SkillRefreshResult:
        """详细 manager 的公共报告：per-source 结论 + 按 bid 归因的变更/失败明细。"""
        scope = SkillRefreshScope.ALL if scopes is None else SkillRefreshScope.BUNDLE
        bundle_id = None if scopes is None else next(iter(scopes), None)
        manager_swapped = self.mcp_manager is not manager
        resources_by_bid = Counter(bid for bid, _resource in listing.pairs)
        rows: dict[str, SkillServerRefresh] = {}
        for bid, state in listing.sources.items():
            outcome = server_outcome_from_enumeration(
                state.status, resources=resources_by_bid.get(bid, 0), error=state.error
            )
            if bid in result.skipped_sources or bid in superseded_bids:
                outcome = SkillServerOutcome(SkillServerOutcomeKind.SUPERSEDED)
            rows[bid] = SkillServerRefresh(bundle_id=bid, outcome=outcome)

        if scopes is None:
            # 全量：registry 有 mcp refs 但已不活跃/未枚举的来源补 INACTIVE 明细（rust `known_sources`）。
            known_sources = {
                str(ref.get("source", "") or "")
                for ref, _orphaned in self._skill_registry.all_refs()
                if str(ref.get("source", "") or "").startswith("mcp:")
            }
            for source in known_sources:
                bid = source[len("mcp:") :]
                if bid in rows:
                    continue
                # 三态探针：只有**确认不可用**才补 INACTIVE；None（manager 不提供该面）不得当作不可用。
                if self._manager_usable_client_state(manager, bid) is not False:
                    continue
                rows[bid] = SkillServerRefresh(
                    bundle_id=bid,
                    outcome=SkillServerOutcome(SkillServerOutcomeKind.INACTIVE),
                )

        failures_by_bid = self._materialization_failures_by_bid(result)

        for bid, row in list(rows.items()):
            outcome = row.outcome
            if manager_swapped:
                outcome = SkillServerOutcome(SkillServerOutcomeKind.SUPERSEDED)
            rows[bid] = replace(
                row,
                outcome=outcome,
                skills_registered=tuple(sorted(result.registered_by_source.get(bid, ()))),
                skills_removed=tuple(sorted(removed_by_source.get(bid, ()))),
                skills_orphaned=tuple(sorted(orphaned_by_source.get(bid, ()))),
                materialization_failures=failures_by_bid.get(bid, ()),
            )

        report = build_report(
            scope=scope,
            bundle_id=bundle_id,
            servers=list(rows.values()),
            active_skill_count=self._active_mcp_skill_count(scopes),
            registry_changed=self._skill_registry.revision != revision_before,
        )
        return replace(report, status=SkillRefreshStatus.SUPERSEDED) if manager_swapped else report

    def _materialization_failures_by_bid(
        self, result: StageMcpSkillsResult
    ) -> dict[str, tuple[SkillMaterializationFailure, ...]]:
        """按 bundle 归因的物化失败明细（URI 字符级净化、统一上限截断）。"""
        out: dict[str, tuple[SkillMaterializationFailure, ...]] = {}
        for bid, failures in result.failed_by_source.items():
            out[bid] = tuple(
                SkillMaterializationFailure(
                    bundle_id=bid,
                    # skill:// URI 是定位字段：只做字符级净化 + 截断；不跑 git URL 脱敏（会整段遮蔽）。
                    uri=truncate_refresh_message(sanitize_text_for_diagnostics(uri)),
                    # staging 已在记录点单次脱敏；此处只截断，避免二次脱敏吞标点。
                    message=truncate_refresh_message(message),
                )
                for uri, message in failures
            )
        return out

    def _build_legacy_skill_report(
        self,
        *,
        manager: object,
        scopes: set[str] | None,
        listing: SkillResourceEnumeration,
        result: StageMcpSkillsResult,
        revision_before: int,
        orphaned: Sequence[str],
        removed_by_source: Mapping[str, list[str]],
    ) -> SkillRefreshResult:
        """旧式 duck-typed manager 的降级报告：无 per-source 枚举状态，但有 staging 失败明细。

        用 ``registered_by_source`` + ``failed_by_source`` 合成 per-source 行：有注册 → SUCCESS（附
        materialization_failures），failure-only → FAILED。全失败 → ``ALL_SERVERS_FAILED``，混合 →
        ``PARTIAL_SUCCESS``，不冒充完整成功。``removed_by_source``（#323）含 fail-closed 丢弃的 name。
        """
        scope = SkillRefreshScope.ALL if scopes is None else SkillRefreshScope.BUNDLE
        bundle_id = None if scopes is None else next(iter(scopes), None)
        changed = self._skill_registry.revision != revision_before
        if self.mcp_manager is not manager:
            return SkillRefreshResult(
                scope=scope,
                bundle_id=bundle_id,
                status=SkillRefreshStatus.SUPERSEDED,
                skills_registered=tuple(sorted(result.registered)),
                registry_changed=changed,
            )
        resources_by_bid = Counter(bid for bid, _resource in listing.pairs)
        failures_by_bid = self._materialization_failures_by_bid(result)
        bids = sorted(set(result.registered_by_source) | set(failures_by_bid))
        rows = []
        for bid in bids:
            registered = result.registered_by_source.get(bid, ())
            # failure-only 的 bid 记为 FAILED：全失败 → ALL_SERVERS_FAILED，混合 → PARTIAL_SUCCESS。
            # （枚举本身成功但全部技能物化失败，不应算 completed。）
            kind = SkillServerOutcomeKind.SUCCESS if registered else SkillServerOutcomeKind.FAILED
            rows.append(
                SkillServerRefresh(
                    bundle_id=bid,
                    outcome=SkillServerOutcome(
                        kind,
                        resources=resources_by_bid.get(bid, 0) if registered else 0,
                    ),
                    skills_registered=tuple(sorted(registered)),
                    skills_removed=tuple(sorted(removed_by_source.get(bid, ()))),
                    materialization_failures=failures_by_bid.get(bid, ()),
                )
            )
        removed = tuple(sorted(name for names in removed_by_source.values() for name in names))
        if rows:
            return build_report(
                scope=scope,
                bundle_id=bundle_id,
                servers=rows,
                active_skill_count=self._active_mcp_skill_count(scopes),
                registry_changed=changed,
                skills_removed=removed,
                skills_orphaned=tuple(sorted(orphaned)),
            )
        return build_report(
            scope=scope,
            bundle_id=bundle_id,
            servers=(),
            active_skill_count=self._active_mcp_skill_count(scopes),
            registry_changed=changed,
            detailed=False,
            skills_registered=tuple(sorted(result.registered)),
            skills_removed=removed,
            skills_orphaned=tuple(sorted(orphaned)),
        )

    def _orphan_mcp_source(self, bundle_id: str) -> list[str]:
        """按**精确** source 把某 mcp 源的全部活跃 SKILL 标孤儿（不删条目）；返回翻转的 name 列表。"""
        source = f"mcp:{bundle_id}"
        flipped: list[str] = []
        for name in self._skill_registry.active_names_for_source(lambda s: s == source):
            if self._skill_registry.mark_orphan(name):
                flipped.append(name)
        return flipped

    def _manager_has_usable_client(self, bundle_id: str) -> bool:
        """生命周期回调用：是否有可用 client（探针异常/async 面 → 保守 True，跳过孤儿标记）。

        无该面（旧式 fake）→ False，维持既有孤儿语义；明确 False → 确认不可用。
        """
        usable, probe_error = self._probe_usable_client(self.mcp_manager, bundle_id)
        if probe_error:
            return True
        return usable is True

    def _on_mcp_client_lifecycle(self, bundle_id: str, event: str) -> None:
        """manager 生命周期回调（同步、无 await、无锁；异常不外溢，绝不打断状态机）。

        - ``started``：标脏该来源并确保后台单飞任务（连接/start/restart 触发的核心入口）。
        - ``stopped``/``unavailable``：若无并发替代的可用 client → 按 source 标孤儿 + 通知。
        """
        try:
            if event == ClientLifecycleEvent.STARTED:
                if self._skill_refresh_stopped:
                    return  # 停机后只允许孤儿标记（下方 stopped/unavailable），不得复活调度
                self._skill_refresh_failed_tokens.pop(bundle_id, None)
                # eager 首装：成功枚举后 MUST 发 server:update_skills（即使集合未变）。
                # 仅在存在 Socket.IO 客户端时登记：无客户端（纯本地 CLI）时 debouncer 的结算
                # 也可能扰动交互式 prompt，且协议通知本就无人可收（后续 Agent 加入会主动拉取）。
                if self.socketio_client is not None:
                    self._skill_force_notify.add(bundle_id)
                self._mark_skill_refresh_dirty(bundle_id)
                self._ensure_skill_refresh_task()
                return
            if event not in (ClientLifecycleEvent.STOPPED, ClientLifecycleEvent.UNAVAILABLE):
                return
            if self._manager_has_usable_client(bundle_id):
                # 已提交的新 client 仍健康（stop/restart 的交接窗口 / 被拒旧 client 的退役）→ 不误标。
                return
            orphaned = self._orphan_mcp_source(bundle_id)
            self._skill_discovered_tokens.pop(bundle_id, None)
            self._skill_refresh_failed_tokens.pop(bundle_id, None)
            self._skill_force_notify.discard(bundle_id)
            self._skill_notify_on_complete.discard(bundle_id)
            if orphaned and not self._skill_refresh_stopped:
                self._skill_debouncer.mark_dirty()
        except Exception:  # pragma: no cover — 外部回调防御
            logger.warning(
                "SKILL lifecycle handling failed for bundle_id=%r event=%r", bundle_id, event, exc_info=True
            )

    def _mark_skill_refresh_dirty(self, scopes: str | set[str] | None = None) -> None:
        """标脏待刷新来源（``None``/全量吞并一切；集合合并）。停机后 no-op。"""
        if self._skill_refresh_stopped:
            return
        if scopes is None or self._skill_refresh_pending is None:
            self._skill_refresh_pending = None
            return
        if isinstance(scopes, str):
            self._skill_refresh_pending.add(scopes)
            return
        self._skill_refresh_pending.update(scopes)

    def _ensure_skill_refresh_task(self) -> None:
        """确保后台单飞任务在跑（一次性 drain-to-idle；空闲即退出）。"""
        if self._skill_refresh_stopped or self._skill_home is None or self.mcp_manager is None:
            return
        if self._skill_refresh_task is not None and not self._skill_refresh_task.done():
            return
        self._skill_refresh_task = asyncio.create_task(self._askill_refresh_loop())

    def _settle_skill_refresh_notifications(self, outcome: "_SkillRefreshOutcome") -> None:
        """结算一轮刷新的通知（后台 loop 与公共 API 共用，规则单一）。

        ``changed`` / eager 成功强制通知 → ``mark_dirty``；lazy 超时补发（§4.4）只结算**本轮实际
        覆盖**的超时来源（不误清无关轮次），结算后从 ``_skill_notify_on_complete`` 扣减。
        """
        timed_out = self._skill_notify_on_complete & outcome.covered
        if (outcome.notify or timed_out) and not self._skill_refresh_stopped:
            self._skill_debouncer.mark_dirty()
        if timed_out:
            self._skill_notify_on_complete -= timed_out

    async def _askill_refresh_loop(self) -> None:
        """消费 pending 的一次性刷新循环；失败轮按 Y9 语义并回 pending，无新事件则退出（不自旋）。"""
        while not self._skill_refresh_stopped:
            pending = self._skill_refresh_pending
            if pending is None:
                scopes: set[str] | None = None
                self._skill_refresh_pending = set()
            elif pending:
                scopes = set(pending)
                self._skill_refresh_pending = set()
            else:
                return
            failed = False
            outcome: _SkillRefreshOutcome | None = None
            revision_before = self._skill_registry.revision
            try:
                outcome = await self._run_skill_refresh(scopes)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("MCP 源 SKILL 刷新轮失败 / skill refresh round failed: %s", e, exc_info=True)
                failed = True
            if outcome is not None:
                self._settle_skill_refresh_notifications(outcome)
            elif self._skill_registry.revision != revision_before and not self._skill_refresh_stopped:
                # 🟡7：失败轮也可能已产生**部分** registry 变更（staging 中途异常）→ 补发通知。
                self._skill_debouncer.mark_dirty()
            new_pending = self._skill_refresh_pending
            arrived = new_pending is None or bool(new_pending)
            if failed:
                if scopes is None:
                    self._skill_refresh_pending = None
                elif self._skill_refresh_pending is not None:
                    self._skill_refresh_pending.update(scopes)
            if not arrived:
                return

    async def aensure_skills_discovered(self, timeout: float | None = None) -> None:
        """惰性发现（``client:get_skills`` 入口）：仅刷新未覆盖的可用 mcp 来源，有界等待、失败不硬。

        已覆盖 → 零开销返回；在途轮次覆盖所需来源 → 直接等待该轮；无 manager/home/停机 → 立即返回。
        超时/异常只记日志并返回当前 registry（wire 请求永不因此硬错）；``CancelledError`` 原样传播。
        """
        if self._skill_refresh_stopped or self.mcp_manager is None or self._skill_home is None:
            return
        manager = self.mcp_manager
        tokens_fn = getattr(manager, "active_skill_source_tokens", None)
        if not callable(tokens_fn):
            return
        try:
            active: dict[str, tuple[object, int]] = tokens_fn()
        except Exception:  # pragma: no cover — 防御性兜底
            return
        # 同一 client 已枚举失败（ENUMERATION_ERROR）且在冷却期内 → 不参与惰性重试，避免永久坏源让
        # 每次 get_skills 都吃满超时；冷却到期后允许再试，lifecycle/通知触发的后台轮次不受此限。
        now = asyncio.get_running_loop().time()

        def _failed_recently(bid: str, token: tuple[object, int]) -> bool:
            failed = self._skill_refresh_failed_tokens.get(bid)
            if failed is None:
                return False
            failed_token, failed_at = failed
            return failed_token == token and (now - failed_at) < _SKILL_FAILED_RETRY_COOLDOWN

        needed = {
            bid
            for bid, token in active.items()
            if self._skill_discovered_tokens.get(bid) != token and not _failed_recently(bid, token)
        }
        if not needed:
            # 已覆盖（或已达失败退避）→ 零开销返回。
            return
        # 本次希望覆盖的来源集（后续超时补发按它与轮次 covered 的交集结算）。
        needed_initial = set(needed)
        bound = _GET_SKILLS_DISCOVERY_TIMEOUT if timeout is None else timeout
        inflight = self._skill_refresh_inflight
        external_covering = False
        if inflight is None:
            external_covering = True  # 外部全量轮覆盖一切
            needed.clear()
        elif inflight:
            external_covering = bool(needed & inflight)
            needed -= inflight
        if needed:
            self._mark_skill_refresh_dirty(needed)
        task = self._skill_refresh_task
        if task is None or task.done():
            if not needed:
                if external_covering:
                    # 外部轮（如通知路径的 _restage_mcp_skills）不登记 task：等其释放单飞锁（有界）。
                    await self._await_skill_refresh_lock(bound, needed_initial)
                return
            self._ensure_skill_refresh_task()
            task = self._skill_refresh_task
            if task is None:
                return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=bound)
        except TimeoutError:
            # lazy 超时：返回当前活跃集合（不清空既有 refs），**被超时轮次覆盖到这些来源时** MUST
            # 补发 server:update_skills（§4.4：无论集合是否变化）。
            self._skill_notify_on_complete.update(needed_initial)
            logger.warning(
                "client:get_skills 惰性发现超时（%ss），返回当前 registry / lazy discovery timed out", bound
            )
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            # shield 的共享轮次被第三方（shutdown）取消：本请求未被取消 → 返回当前 registry，不硬错。
            logger.warning("client:get_skills 共享刷新轮次被取消，返回当前 registry / shared refresh cancelled")
        except Exception as e:
            logger.error("client:get_skills 惰性发现失败 / lazy discovery failed: %s", e, exc_info=True)

    async def _await_skill_refresh_lock(self, timeout: float, needed: set[str]) -> None:
        """有界等待单飞锁释放（外部在途轮次完成）；超时把 ``needed`` 登记为待补发来源。

        #323：成功获锁**不清** ``_skill_notify_on_complete``——外部轮由
        :meth:`_settle_skill_refresh_notifications` 按「**实际覆盖**的超时来源」结算；此处盲清会把
        未被该轮覆盖的来源一并丢弃（§4.4 的 MUST 补发将永久丢失）。标记只由覆盖轮结算。
        时序依据：结算发生在 ``_run_skill_refresh`` 释放锁**之后、同一事件循环步内**（调用方
        :meth:`_restage_mcp_skills` 在两者之间无 await），因此本方法获锁成功时覆盖轮必已结算完毕；
        该「无 await」不变量由 `_restage_mcp_skills` 的注释显式守护。
        """
        acquired = False
        try:
            await asyncio.wait_for(self._skill_refresh_lock.acquire(), timeout=timeout)
            acquired = True
        except TimeoutError:
            self._skill_notify_on_complete.update(needed)
            logger.warning(
                "client:get_skills 等待外部 SKILL 刷新轮次超时（%ss），返回当前 registry", timeout
            )
        finally:
            if acquired:
                # 仅释放锁；待补发标记由外部轮的 _settle_skill_refresh_notifications 结算（覆盖才清）。
                self._skill_refresh_lock.release()

    # ── #317 B：公共结构化 MCP SKILL 刷新 API ─────────────────────────────────
    async def arefresh_mcp_skills(self) -> SkillRefreshResult:
        """刷新**全部**已连接 mcp 源的 SKILL，等待完成并返回结构化结果 / Refresh all MCP sources.

        只作用于 ``mcp:`` 源；user / marketplace 不动。与后台生命周期刷新共用单飞锁（串行），
        返回本轮真实结果。集合实际变化时经既有 debouncer 发 ``server:update_skills``（协议 MUST）。

        状态见 :class:`SkillRefreshStatus`：成功空集 / 完整成功 / 部分失败（按 bundle 定位）/
        整体失败 / UNAVAILABLE / SUPERSEDED。取消：``CancelledError`` 原样传播，锁释放，已提交的
        部分结果保留，下一次刷新按成功全量列表收敛。宿主可自行 ``asyncio.wait_for`` 加预算（本 API
        不加隐藏超时；单 source 枚举/单子资源读取已分别有 30s 上界）。

        说明 / Note: 本方法按 :meth:`_settle_skill_refresh_notifications` 结算本轮的 wire 通知——
        registry 真实变化 / eager force / lazy 超时补发（本轮覆盖的超时来源；§4.4）；调用前已置脏的
        lifecycle 后台 pending **不被吞并**——公共轮之后可能再枚举一次（单飞保证不并发，通知经去抖
        合并，无重复 wire）。
        """
        return await self._askill_refresh_report(None)

    async def arefresh_mcp_skills_for(self, bundle_id: str) -> SkillRefreshResult:
        """刷新**单个** mcp 源的 SKILL 并返回结构化结果 / Refresh one MCP source by bundle_id.

        bundle 未激活/已停止（含语法合法但未配置的 id）→ 不枚举，既有技能按精确 source 标孤儿
        （文件保留），返回 ``servers=[INACTIVE]`` + ``SUCCESS_EMPTY``（对齐 rust-sdk #311 的 scoped
        分支；宿主应以 inventory 校验 id，勿把未知 id 的 ``SUCCESS_EMPTY`` 展示成"刷新成功"）。
        **语法非法**的 id 不抛异常，返回 ``UNAVAILABLE`` 并附脱敏错误。
        """
        if not is_valid_bundle_id(bundle_id):
            return unavailable_result(
                SkillRefreshScope.BUNDLE,
                bundle_id=bundle_id,
                error=f"invalid bundle_id: {bundle_id!r}",
            )
        return await self._askill_refresh_report({bundle_id})

    async def _askill_refresh_report(self, scopes: set[str] | None) -> SkillRefreshResult:
        """公共刷新入口：门闸 → 单飞轮（want_report）→ 通知/惰性补发结算 → 报告。"""
        scope = SkillRefreshScope.ALL if scopes is None else SkillRefreshScope.BUNDLE
        bundle_id = None if scopes is None else next(iter(scopes), None)
        if self._skill_refresh_stopped:
            return unavailable_result(scope, bundle_id=bundle_id, error="computer is stopped")
        if self.mcp_manager is None or self._skill_home is None:
            return unavailable_result(
                scope,
                bundle_id=bundle_id,
                error="MCP manager or SKILL home is not ready",
            )
        revision_before = self._skill_registry.revision
        try:
            outcome = await self._run_skill_refresh(scopes, want_report=True)
        except asyncio.CancelledError:
            # 取消：已提交的部分变更仍需通知；随后原样传播（锁由 _run_skill_refresh 的上下文释放）。
            if self._skill_registry.revision != revision_before and not self._skill_refresh_stopped:
                self._skill_debouncer.mark_dirty()
            raise
        if outcome.report is None:  # pragma: no cover — want_report 恒返回报告；防御性兜底
            return unavailable_result(scope, bundle_id=bundle_id, error="refresh produced no report")
        # 公共轮次也可能是 lazy 超时的完成轮：与后台 loop 共用同一结算规则（§4.4）。
        self._settle_skill_refresh_notifications(outcome)
        return outcome.report

    def attach_mcp_manager(self, manager: MCPServerManager) -> None:
        """装入外部构造的 manager 并安装生命周期回调（集成夹具/宿主注入用）。

        说明 / Note: 多 Computer 共享同一个 manager 不支持（回调 last-wins）；每个 Computer 应持有
        独立 manager（staging 磁盘隔离另见文档）。本方法重置技能刷新状态（与 boot_up 对称），
        使 shutdown 后再注入新 manager 的宿主路径也能重新触发发现。
        **旧 manager 的关闭归属宿主**：attach 只解绑其 lifecycle callback，不 close；若旧 manager 仍在
        运行，宿主负责其生命周期。SKILL Home 未解析时在此解析（供未走 boot 的宿主路径使用）。
        """
        previous = self.mcp_manager
        if previous is not None and previous is not manager:
            try:
                previous.set_client_lifecycle_callback(None)
            except Exception:  # pragma: no cover — 旧 manager 防御
                logger.warning("failed to unbind lifecycle callback from previous MCP manager", exc_info=True)
        if self._skill_refresh_task is not None and not self._skill_refresh_task.done():
            self._skill_refresh_task.cancel()
        self._skill_refresh_task = None
        self._skill_refresh_stopped = False
        self._skill_refresh_pending = set()
        self._skill_refresh_inflight = set()
        self._skill_discovered_tokens.clear()
        self._skill_refresh_failed_tokens.clear()
        self._skill_force_notify.clear()
        self._skill_notify_on_complete.clear()
        if self._skill_home is None:
            try:
                self._skill_home = self._resolve_skill_home()
            except Exception as e:  # pragma: no cover — 防御性兜底
                logger.error(f"attach_mcp_manager: SKILL Home 解析失败: {e}", exc_info=True)
        self.mcp_manager = manager
        manager.set_client_lifecycle_callback(self._on_mcp_client_lifecycle)

    def _reconcile_orphans(
        self, present_names: set[str], source_pred: Callable[[str], bool]
    ) -> list[str]:
        """
        **旧式 duck-typed manager 回退 / user 源**的孤儿对账（按源谓词限定）/ Orphan reconciliation for
        the legacy manager fallback and the user source.

        当前活跃、``source_pred(source)`` 命中、但本轮 ``present_names`` 未出现的 SKILL →
        :meth:`SkillRegistry.mark_orphan`（消失即从 ``get_skills`` 排除；恢复由 staging 的 ``register_or_update``
        命中孤儿条目自动完成）。``source_pred`` 把对账**限定在单一源**——user（``== SOURCE_USER``）/
        后续 marketplace（#61）各自传入谓词，互不误标。**detailed mcp manager 不走本方法**：其成功全量
        列表缺席由 :meth:`_arefresh_mcp_skills_locked` 做 **unregister（移除）**（skill.md §5）。
        ``source_pred`` confines reconciliation to a single source so the others are never mis-orphaned.
        """
        flipped: list[str] = []
        for ref in self._skill_registry.active_refs():
            source = ref.get("source", "") or ""
            name = ref.get("name", "") or ""
            if name and name not in present_names and source_pred(source):
                if self._skill_registry.mark_orphan(name):
                    flipped.append(name)
        return flipped

    # ── v0.2.1 事件触发链：去抖结算 + user 源 watcher（S14，#67）────────────────
    async def _emit_update_skills_now(self) -> None:
        """
        去抖器结算末端：向信令服务器推送 ``server:update_skills`` / Debouncer settlement sink。

        无 Socket.IO 客户端 → no-op；客户端侧按「已确认在房 ∧ 在册」判据决定发送或**记入待补发**（#223，
        见 ``SMCPComputerClient._emit_or_defer_office_update``）。该协程是
        :class:`SkillEventDebouncer` 的 ``on_emit``，**不**应被事件处理器裸调（一律经去抖器 :meth:`mark_dirty`）。
        """
        client = self.socketio_client
        if client is None:
            logger.debug("Socket.IO 客户端不存在或已释放，跳过 SKILL 更新上报 / no client, skip update_skills")
            return
        await client.emit_update_skills()

    async def _invalidate_user_skills(self) -> None:
        """
        缓存失效（文件源重扫）：就地重扫 user 源 DropIn 并对账孤儿 / Invalidate by rescanning user-source DropIn。

        设计 §8.1「缓存失效」对**文件源**的落实——watcher/CLI 标脏后、emit 前重扫 ``<home>/user/``
        （``stage_user_skills`` 幂等 ``register_or_update``，#116 起仅 home 单根），并把本轮
        未发现的 user 源 SKILL 标孤儿（磁盘删除即从 ``get_skills`` 排除）。mcp 源由其 ``ResourceListChanged``
        处理器即时重物化，**不**在此重复。SKILL Home 未就绪 → no-op。

        **同步执行、不卸载线程池**：:class:`SkillRegistry` 按设计为单事件循环线程访问、无锁；``stage_user_skills``
        会写 Registry，若经 ``asyncio.to_thread`` 在 worker 线程改 ``_entries``，将与循环线程的 ``active_refs``
        迭代（``client:get_skills``）/ mcp 重物化产生数据竞争（``dict changed size during iteration`` / 撕裂写）。
        user DropIn 扫描仅遍历少量目录、读少量 ``SKILL.md``（亚毫秒~低毫秒），同步执行不构成有意义阻塞，
        并守住 Registry 单线程不变量。Run synchronously on the loop thread to preserve the Registry's
        single-thread (lock-free) invariant; the user-DropIn scan is tiny and does not meaningfully block.
        """
        if self._skill_home is None:
            return
        try:
            discovered = stage_user_skills(self._skill_registry, self._skill_home)
            self._reconcile_orphans(set(discovered), lambda s: s == SOURCE_USER)
        except Exception as e:  # pragma: no cover — 防御性兜底（staging 内部已各自降级）
            logger.error(f"user 源重扫 / 对账失败 / user-source rescan failed: {e}", exc_info=True)

    def _start_skill_watcher(self) -> None:
        """
        启动 user 源 DropIn 文件 watcher / Start the user-source DropIn file watcher。

        监控根 = ``<home>/user/``（递归、过滤 ``SKILL.md``，**不**监 marketplace clone 树；#116 起仅
        home 单根）。watchdog 回调在独立线程触发 → 经 ``loop.call_soon_threadsafe`` marshal 回事件
        循环线程调去抖器 :meth:`mark_dirty`。已有 watcher → 先停。SKILL Home 未就绪 → no-op。
        """
        if self._skill_home is None:
            return
        if self._skill_watcher is not None:
            self._skill_watcher.stop()
        loop = asyncio.get_running_loop()
        debouncer = self._skill_debouncer

        def _marshal() -> None:
            try:
                loop.call_soon_threadsafe(debouncer.mark_dirty)
            except RuntimeError:  # pragma: no cover — 事件循环已关闭（停机竞态）/ loop closed during shutdown
                pass

        watcher = SkillFileWatcher(_marshal, use_polling=self._skill_watch_polling)
        watcher.watch([user_dropin_root(self._skill_home)])
        self._skill_watcher = watcher

    def mark_skill_internal_write(self, path: str | Path) -> None:
        """
        给 SKILL 文件 watcher 打内部写标记 / Mark an internal write for the SKILL file watcher。

        供 CLI / SDK 在**写入被监控的 user 源 DropIn 路径**后调用，避免自写触发 watcher 重载循环（对标 CC
        ``markInternalWrite``）。watcher 未启动 → no-op。
        """
        if self._skill_watcher is not None:
            self._skill_watcher.mark_internal_write(path)

    def _render_variables(self) -> dict[str, str]:
        """
        预定义渲染变量（对标 VS Code，§9.1）/ Predefined render variables (VS Code parity)。

        ``userHome``=用户主目录；``pathSeparator``=``os.sep``。``${env:VAR}`` 不在此（由 render 直接读
        进程环境）。#116：``${workspaceFolder}`` 已随 workdir 概念瘦身停产（按未知占位符原样保留）。
        """
        return {
            "userHome": os.path.expanduser("~"),
            "pathSeparator": os.sep,
        }

    def _apply_env_file(self, rendered: dict[str, Any]) -> dict[str, Any]:
        """
        合并 ``envFile`` 的 ``KEY=VALUE`` 进 stdio server 的 ``env``（显式 env 胜，§9.1）/ Merge envFile into env。

        仅对 stdio（``server_parameters.env`` 存在）生效；sse/http 无 env 字段，原样返回。envFile **路径**
        已在 :meth:`ConfigRender.arender` 渲染（``${input:}`` 等已展开）。**显式 ``env`` 同名项覆盖
        envFile**（显式胜）。本方法不改 ``envFile`` 字段本身（spawn 仅消费 ``server_parameters.env``）。
        """
        env_file = rendered.get("envFile") or rendered.get("env_file")
        if not env_file or not isinstance(env_file, str):
            return rendered
        params = rendered.get("server_parameters")
        if not isinstance(params, dict) or ("env" not in params and "command" not in params):
            # 非 stdio（sse/http 无 env/command）→ envFile 不适用，记 WARN（已填但被忽略）+ 原样返回。
            # non-stdio (sse/http) → envFile not applicable; WARN that it is ignored, then passthrough.
            name = rendered.get("name", "unknown")
            srv_type = rendered.get("type", "unknown")
            logger.warning(f"envFile 在非 stdio（{srv_type}）server 上不适用，已忽略: {name} / envFile ignored on non-stdio server")
            return rendered
        file_env = load_env_file(Path(env_file))
        if not file_env:
            return rendered
        explicit_env = params.get("env") or {}
        # 显式 env 同名项胜：先铺 envFile，再覆盖以显式值 / explicit env wins over envFile
        params["env"] = {**file_env, **explicit_env}
        rendered["server_parameters"] = params
        return rendered

    def _validate_raw_shape(self, server: MCPServerConfig | dict[str, Any]) -> MCPServerConfig:
        """**仅形状校验** + bundle_id 物化，**不解析 input**（#192 / §5.13：渲染推迟到实际启动）。

        boot / mount（amount_server / durable add）登记 raw 声明前调用；InputResolution 类错误
        不在此 surface（值解析在 materialize 时发生）。dict 入参经 TypeAdapter 归一为模型。
        """
        if isinstance(server, dict):
            raw_model: MCPServerConfig = TypeAdapter(MCPServerConfig).validate_python(server)
        else:
            raw_model = server
        return raw_model.model_copy(update={"bundle_id": resolve_bundle_id(raw_model)})

    async def _materialize_for_start(self, bundle_id: str, raw: MCPServerConfig) -> MCPServerConfig:
        """manager materializer（§5.13）：实际启动/restart 前从 raw 声明重解析出 rendered config。

        §5.11 scope 取自挂载时登记的 :class:`_RawServerEntry`（``_amount_raw`` 在 manager 调用前登记
        新条目，故 restart-with-update 时读到的是**新** entry 的 scope——同 bundle_id 下 scope 稳定）。
        session 复用 resolver 持有的会话（REPL/交互宿主经 update_inputs 注入）。
        """
        entry = self._active_raw.get(bundle_id)
        plugin = entry.plugin if entry is not None else None
        marketplace = entry.marketplace if entry is not None else None
        # 注入的自定义 resolver（如测试/嵌入宿主的 dict resolver）可能不继承 BaseInputResolver（无 session 属性）→ getattr 容错。
        session = getattr(self._input_resolver, "session", None)
        # #208：Input 解析串行化——并发启动期间**一次至多一个交互请求在飞**。锁只覆盖本次 render
        # （提示期间的等待），**不**覆盖 spawn；幂等启动在 manager 侧早于本回调返回，故根本不进锁。
        # 位置对齐 rust：rust 在 materialize 闭包内取 mcp_input_resolve_lock。
        async with self._mcp_input_lock:
            _raw, rendered = await self._arender_and_validate_server(
                raw, session=session, plugin=plugin, marketplace=marketplace
            )
        return rendered

    async def _arender_and_validate_server(
        self,
        server: MCPServerConfig | dict[str, Any],
        *,
        session: PromptSession | None = None,
        plugin: str | None = None,
        marketplace: str | None = None,
    ) -> tuple[MCPServerConfig, MCPServerConfig]:
        """
        动态渲染并校验单个 MCP 服务器配置，支持原始字典或模型实例。
        Render and validate a single MCP server config dynamically, supporting raw dict or model instance.

        规则 Rules:
          - 使用 ConfigRender 对包含 ${input:...} 的占位符进行惰性渲染，解析时依赖当前 InputResolver。
          - 渲染后使用 Pydantic 校验并生成不可变模型对象（确保最终为类型安全且不可变）。

        Args:
          - server (MCPServerConfig | dict[str, Any]): 待处理的配置，可以是 Pydantic 模型或原始字典。| The config to process, can be
                a Pydantic model or a raw dict.
          - session (PromptSession | None, optional): 若渲染过程中需要交互式输入解析，使用的 Prompt 会话；可为空表示静默解析。 |
                Prompt session used for interactive resolving during rendering; can be None for silent resolving.

        Returns:
          - tuple[MCPServerConfig, MCPServerConfig]:
            中文: ``(raw_with_bundle, rendered_with_bundle)`` 二元组（#149）。两者 ``bundle_id`` 均物化为同一 derive-on-raw
                值；``raw`` = **未渲染** config（占位符字面保留，供 get_config wire 保真、绝不外泄已解析 secret），
                ``rendered`` = 渲染校验后的不可变 config（供 manager 物化 / spawn）。
            English: ``(raw_with_bundle, rendered_with_bundle)`` (#149). Both carry the same materialized ``bundle_id``;
                ``raw`` is the un-rendered config (placeholders kept, feeds the get_config wire — resolved secrets never
                leave the Computer), ``rendered`` is the validated immutable config (feeds manager materialization / spawn).

        Raises:
          - InputNotFoundError:
            中文: 当渲染中引用了未定义的 input 占位符时抛出（异常会被向上抛，由调用者决定回退策略）。
            English: Raised when an undefined input placeholder is referenced during rendering (propagated to caller).
          - Exception:
            中文: 其他渲染/校验阶段发生的异常，将被记录日志并继续向上抛出。
            English: Other exceptions during render/validation are logged and re-raised.

        Notes:
          - 中文: 若传入的是字典，将使用 TypeAdapter(MCPServerConfig) 进行模型解析；若为模型实例，则按其具体类型进行校验。
          - English: If input is a dict, TypeAdapter(MCPServerConfig) is used; if it's a model instance, its concrete type validates.
        """

        # §5.13（#192，镜像 rust）per-render map：先收集 raw 中引用的 ${input:<id>} → 逐 id 解析**一次** →
        # 渲染查 map。保证单次渲染中相同 id 只解析一次（6景⑤；command 每次实际启动恰好执行一次）；
        # 未定义 id（InputNotFound）跳过 → 渲染期 KeyError 字面保留（VS Code parity，行为不变）；
        # 其余结构化错误（Missing/InvalidSelection/ResolverFailed）立即上抛（与旧惰性解析同序等价——
        # 引用即使用）。§5.11 scoped 解析仍经 aresolve_by_id(plugin=..., marketplace=...) 内部完成。
        referenced = collect_referenced_input_ids(server if isinstance(server, dict) else server.model_dump(mode="json"))
        resolved_values: dict[str, Any] = {}
        for input_id in referenced:
            try:
                resolved_values[input_id] = await self._input_resolver.aresolve_by_id(
                    input_id, session=session, plugin=plugin, marketplace=marketplace
                )
            except InputNotFoundError:
                logger.warning(f"未定义的输入占位符: {input_id} / Undefined input placeholder: {input_id}")
                continue  # 未定义 → 占位符字面保留

        async def _resolve_from_map(input_id: str) -> Any:
            # map 未命中（未定义 input）→ KeyError → render._aresolve_token 字面保留（VS Code parity）
            return resolved_values[input_id]

        variables = self._render_variables()
        try:
            if isinstance(server, dict):
                raw = server
                # BundleID 取 raw（protocol#17）：注入前配置即身份来源。构 raw model 求 bundle_id
                # （占位 ${input:*} 按字面参与摘要）。注：raw 若在**非字符串**字段（如 timeout）含占位会在此
                # 提前校验失败——属边角（§9.4 占位面向字符串字段），正常配置不触及。
                raw_model: MCPServerConfig = TypeAdapter(MCPServerConfig).validate_python(raw)
                rendered = await self._config_render.arender(raw, _resolve_from_map, variables=variables)
                rendered = self._apply_env_file(rendered)
                # 使用 TypeAdapter 将 union 类型解析为具体模型
                validated: MCPServerConfig = TypeAdapter(MCPServerConfig).validate_python(rendered)
            else:
                raw = server.model_dump(mode="json")
                raw_model = server  # 模型入参即未渲染 raw（self._mcp_servers / 调用方原样）
                rendered = await self._config_render.arender(raw, _resolve_from_map, variables=variables)
                rendered = self._apply_env_file(rendered)
                validated = type(server).model_validate(rendered)
            # 物化 bundle_id：在 RAW 配置上 derive-on-load（protocol#15/#17），注入渲染后 config——
            # 使 config.bundle_id 解析后恒有值、作 no-double-open 去重键跨渲染阶段稳定。model_copy 不重跑
            # validator（resolved 已合法）。生成不在 Pydantic（config frozen）。
            resolved_bundle_id = resolve_bundle_id(raw_model)
            # #149：并列返回 (raw-with-bundle, rendered-with-bundle)。raw 供 get_config wire 保真（占位符字面保留），
            # rendered 供 manager 物化 / spawn。二者 bundle_id 均物化为同一 derive-on-raw 值（no-double-open 跨渲染稳定）。
            # DRY：复用同一次 raw_model / validated，不二次校验。
            return (
                raw_model.model_copy(update={"bundle_id": resolved_bundle_id}),
                validated.model_copy(update={"bundle_id": resolved_bundle_id}),
            )
        except Exception as e:
            name = (server.get("name") if isinstance(server, dict) else getattr(server, "name", "unknown")) or "unknown"
            if isinstance(e, ValidationError):
                # #289 审查 🔴2：pydantic 的 str/追溯都会回显 `input_value`——此处校验的是**渲染后**配置
                # （`${input:secret}` 已解析），原样落 ERROR 日志即泄密。只报字段/条数，且不带 traceback。
                logger.error("动态渲染/校验MCP配置失败: %s - %s", name, exception_text(e))
            else:
                logger.error(f"动态渲染/校验MCP配置失败: {name} - {e}", exc_info=True)
            raise e

    # ════════════════════════════════════════════════════════════════════════════
    # 双路径 MCP-server CRUD（#137 ②，父 #135：对齐 rust-sdk ``crates/smcp-computer/src/computer.rs``）
    # Dual-path MCP-server CRUD (aligns rust-sdk).
    #
    # 一句话分流规则（与 rust 完全同构）：**「用户此刻在声明一个 server」→ durable（落盘+重启存活）；
    # 「把别处已是真相的东西投影进 runtime」→ transient（纯运行期、不落盘）。**
    #   - durable  ：:meth:`aadd_or_aupdate_server` / :meth:`aadd_or_aupdate_server_in_scope` / :meth:`aremove_server`
    #                （REPL ``server add``/``rm``、外部 API 用户显式增删）。对齐 rust ``add_or_update_server*`` / ``remove_server``。
    #   - transient：:meth:`amount_server` / :meth:`aunmount_server_by_id`
    #                （boot 读已声明 mcp.json 挂载、``--config @file`` 加载、plugin/治理 D2 挂载/重挂）。对齐 rust
    #                ``mount_server`` / ``unmount_server_by_id``。
    #
    # 寻址（#143 / R4，协议 sdk-api-guidance §5.1）：本类**公开 API 一律收 bundle_id，无 name 启发式**。历史的
    #   ``aunmount_server(name)`` 便捷入口已**删除**（它是库层最后一个 name 入口；零生产调用方——plugin
    #   disable/uninstall/marketplace 级联走 ``aunmount_server_by_id``）。name→bundle_id 解析只存在于人机面
    #   :mod:`a2c_smcp.computer.cli.resolve`，那里未命中/多命中可交互报错；库层做启发式回退会让每个外部集成方
    #   各继承一次不可靠推断（name 空间与 id 空间在缺省派生下大面积重叠）。
    #
    # §12 R2 revision 分账（对齐 rust）：durable 落盘属 **config** 轴变化、transient 属纯 **capability** 轴。python 侧
    #   **capability** 上报由 manager 物化经 ``_on_manager_change`` → ``emit_update_tool_list`` **自动**触发（两路径皆有）；
    #   **config** 上报（``emit_update_config``/``notify:update_config``）由 **调用方（CLI/外部宿主）** 驱动——现状即
    #   REPL durable 路径 emit、boot/plugin transient 路径不 emit，恰好满足分账，故 SDK 层**不在** CRUD 方法内 emit
    #   config（保持既有「client owns Socket.IO 上报」分层，#93；rust 内部 bump 属实现细节，概念对齐即可，#135）。
    # ════════════════════════════════════════════════════════════════════════════

    async def _amount_raw(
        self,
        raw_cfg: MCPServerConfig,
        *,
        plugin: str | None,
        marketplace: str | None,
        start: bool = True,
    ) -> None:
        """物化 **raw 声明** 进 manager（#192 / §5.13：**不 eager render**——实际启动时经 materializer 从 raw 重解析）。

        durable 与 transient 两路径的**共享核**。manager 惰性初始化于此单点（注入 materializer）。

        #149：``raw_cfg`` 随物化登记进 ``_active_raw``（含 §5.11 plugin scope 上下文）供 get_config wire 取 body
        （占位符字面保留）与 materializer 重现挂载时的 scoped 解析。运行期同 bundle_id = 覆盖（与 manager
        ``_add_or_update`` 原地更新语义一致）。
        """
        if self.mcp_manager is None:
            # #227：停机后的懒挂载重开通知生命周期（去抖器已被 shutdown 关闭）。
            self._open_resource_refresh()
            self.mcp_manager = self._new_manager()
        bid = resolve_bundle_id(raw_cfg)
        # 先登记 raw（auto-connect start 的 materializer 需按 bundle_id 查 scope），manager add 失败则**恢复旧条目**
        # （transactional：attempted≠running 不变式——失败不留 map 漂移，且**不得销毁仍在运行的旧 raw**：
        # update-in-place restart 的 materialize 失败时旧进程按 §5.13 保留，wire 投影（get_config）必须仍可 join 回
        # 旧 raw，否则 fail-closed 省略仍在运行的 server）。身份复核防并发：仅当自己的登记仍在位才撤销/恢复
        # （并发 mount 同 bid 时不得误删后到的条目）。
        entry = _RawServerEntry(config=raw_cfg, plugin=plugin, marketplace=marketplace)
        previous = self._active_raw.get(bid)
        self._active_raw[bid] = entry
        try:
            await self.mcp_manager.aadd_or_aupdate_server(raw_cfg, start=start)
        except Exception:
            if self._active_raw.get(bid) is entry:
                if previous is not None:
                    self._active_raw[bid] = previous
                else:
                    self._active_raw.pop(bid, None)
            raise

    @staticmethod
    def _raw_body_for_disk(server: MCPServerConfig | dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """从入参取**未渲染 raw** server 定义体（map key = ``name``，body 不含 name）/ Extract the un-rendered raw body。

        **D1 铁律**：durable 落盘取此 raw（占位 ``${input:}`` / ``${env:}`` 字面保留），**绝不写渲染后 secret**
        （值不离 Computer，§9.1）。dict 入参原样、model 入参 ``model_dump(mode="json")``；剥离 ``name``（身份由
        ``servers.<name>`` map key 承载，与 :func:`resolve_mcp_config` 读取契约一致，杜绝 name/key 冗余漂移）。
        """
        raw = dict(server) if isinstance(server, dict) else server.model_dump(mode="json")
        name = raw.get("name")
        if not name or not isinstance(name, str):
            raise ValueError("server config must carry a non-empty 'name' for durable persistence")
        body = {k: v for k, v in raw.items() if k != "name"}
        return name, body

    # ── transient 路径（纯运行期，不落盘）/ transient path (runtime-only, no disk write) ──────────────

    async def amount_server(
        self,
        server: MCPServerConfig | dict[str, Any],
        *,
        session: PromptSession | None = None,
        plugin: str | None = None,
        marketplace: str | None = None,
        start: bool = True,
    ) -> None:
        """**运行期挂载**一个 MCP server（渲染校验 → 物化，**不落盘**）/ Transient mount (no disk write)。

        对齐 rust ``mount_server``。语义 = 本 SDK 历史 ``aadd_or_aupdate_server`` 的**原状**（现已 flip 为 durable，
        故抽此新名承接纯运行期投影）。用于「把别处已是真相的东西投影进 runtime」：boot 读已声明 mcp.json 各 scope
        （含 ``--mcp-config`` flag 层）挂载、plugin/治理 bundled 重挂——这些**不应回写** mcp.json（否则双源 /
        每 boot 重写 / scope 漂移，见 #138）。只 bump **capability**（manager 物化自动上报），不碰持久 config。

        Args:
            server: 待挂载配置，可为模型或原始字典。
            session: Computer 管理 Session（交互式 input 解析用）。
            plugin / marketplace: plugin 实时挂载 D2 上下文（#69 Group A）；非 None 时 bundled server 的裸
                ``${input:id}`` 解析到带前缀池条目 ``<plugin>@<marketplace>/<id>``（§9.3 D2）。普通来源传 None。
            start: ``False`` = **只挂载不启动**（#208）。治理恢复需要「先挂完所有、再经统一批量启动器启动」
                （与单启 / ``start all`` 共享同一并发上限）——故其 ``register_server`` 回调传 ``False``，
                启动收在挂载循环之后。缺省 ``True`` = 既有「挂载并按 ``auto_connect`` 启动」语义不变。
        """
        # #192 / §5.13：mount 只做形状校验 + 登记 raw（**不解析 input**——实际启动经 materializer 从 raw 重解析，
        # 对齐 rust ``mount_server``）。
        raw_cfg = self._validate_raw_shape(server)
        await self._amount_raw(raw_cfg, plugin=plugin, marketplace=marketplace, start=start)

    async def aunmount_server_by_id(self, bundle_id: str) -> None:
        """按 **bundle_id** 纯运行期**停摘**一个 server（不删声明、不落盘）/ Transient unmount by bundle_id。

        对齐 rust ``unmount_server_by_id``。manager 未建 / 无匹配 → no-op（避免 ``manager.aremove_server`` 的
        ``KeyError``）。durable :meth:`aremove_server` 停摘段复用本方法。
        """
        if self.mcp_manager is None:
            return
        if any(resolve_bundle_id(cfg) == bundle_id for cfg in self.mcp_manager.server_configs()):
            await self.mcp_manager.aremove_server(bundle_id)
            self._active_raw.pop(bundle_id, None)  # #149 hygiene（读时以 manager 集为准，非正确性关键）

    # ── durable 路径（落盘 raw + 重启存活）/ durable path (persist raw + survive restart) ─────────────

    async def aadd_or_aupdate_server(
        self,
        server: MCPServerConfig | dict[str, Any],
        *,
        session: PromptSession | None = None,
        plugin: str | None = None,
        marketplace: str | None = None,
    ) -> None:
        """**持久声明**一个 MCP server（默认落 **Local**）并物化 / Durably declare a server (defaults to Local)。

        对齐 rust ``add_or_update_server``（:1978 ``add_or_update_server_in_scope(server, Local)``）。**破坏性变更**
        （#135/#137）：历史此方法为纯运行期，现 flip 为持久——落盘 ``mcp.local.json``（不入 git、boot 读取、重启
        存活）+ 运行期物化。用于「用户此刻在声明一个 server」（REPL ``server add``、外部 API 用户新增）。纯运行期
        投影请改用 :meth:`amount_server`。

        Args 同 :meth:`amount_server`（保留 ``plugin`` / ``marketplace`` D2 上下文 kwargs）。
        """
        await self.aadd_or_aupdate_server_in_scope(
            server,
            McpWriteScope.LOCAL,
            session=session,
            plugin=plugin,
            marketplace=marketplace,
        )

    async def aadd_or_aupdate_server_in_scope(
        self,
        server: MCPServerConfig | dict[str, Any],
        scope: McpWriteScope,
        *,
        session: PromptSession | None = None,
        plugin: str | None = None,
        marketplace: str | None = None,
    ) -> None:
        """**持久声明**一个 MCP server 到**显式 scope** 并物化 / Durably declare a server into an explicit scope。

        对齐 rust ``add_or_update_server_in_scope``（:1992）。``scope`` ∈ ``Local``（``mcp.local.json`` 不入 git）/
        ``Project``（``mcp.json`` 入 git、团队共享）/ ``User``（``$XDG_CONFIG_HOME/a2c`` 全局）。**改已有 server 恒落其
        origin scope**（① :func:`upsert_mcp_server` 已保证，``scope`` 仅对新声明生效，杜绝跨 scope 漂移）。

        流程（对齐 rust）：**先形状校验**（早失败、不落盘；#192 起不解析 input——渲染推迟到实际启动）→ 取
        **未渲染 raw**（D1）→ 经 ① 落盘 raw → :meth:`_amount_raw` 物化 raw 声明。落盘属 config 轴、物化属
        capability 轴（分账见类内双路径块注释）。

        :raises McpConfigCorruptError: 目标 ``mcp.json`` 结构损坏（① 拒绝覆盖以免销毁既有内容）。
        """
        # 1. 先形状校验（早失败：损坏配置在落盘前抛出，绝不留下盘上声明而运行期未挂的半态）。
        #    #192 / §5.13：**不解析 input**（对齐 rust——落盘 raw + mount raw；input 值在下次实际启动解析，
        #    缺失 input 不再阻断声明落盘，而是 start/restart 时 surface 结构化错误）。
        raw_cfg = self._validate_raw_shape(server)
        # 2. 取未渲染 raw 落盘（D1：占位字面保留、绝不写 secret）。
        name, raw_body = self._raw_body_for_disk(server)
        result = upsert_mcp_server(name, raw_body, scope=scope, env=self._resolve_env(), cwd=self._resolve_cwd())
        # 3. 物化 raw 声明（capability 自动上报；config 上报由调用方驱动，见分账注释）。
        await self._amount_raw(raw_cfg, plugin=plugin, marketplace=marketplace)
        # 4. #167 子问题 1：后置遮蔽检测——写入成功但被更高优先级只读层（flag/embed/policy）遮蔽时 WARN。
        #    upsert_mcp_server 的 origin 快照不传 flag_config_path/embed_servers（见其 docstring 已知代价），
        #    故此处补全量解析。对标 aremove_server 的只读 origin 检测（L1124-1137）。
        if result.changed:
            declarations = self.resolve_mcp_declarations(env=self._resolve_env(), cwd=self._resolve_cwd())
            resolved_srv = declarations.servers.get(name)
            if resolved_srv is not None and not is_writable_origin(resolved_srv.origin):
                logger.warning(
                    "server %s was written to scope %s but is SHADOWED by the %s layer (higher priority). "
                    "The effective configuration comes from the %s layer, not from your write. "
                    "To make your change take effect, remove or modify the declaration in the shadowing layer.",
                    name, result.scope.value, resolved_srv.origin.value, resolved_srv.origin.value,
                )

    def resolve_mcp_declarations(
        self, *, env: Mapping[str, str] | None = None, cwd: Path | None = None,
    ) -> ResolvedMcpConfig:
        """当次 boot 的**非-plugin 声明面**（协议 §2.5-5 权威集的非-plugin 部分）/ This boot's non-plugin declaration surface。

        = :func:`resolve_mcp_config` 全量层 + 本 Computer 的两条 **boot 声明式输入**：
        ``--mcp-config``（flag 层，:attr:`_mcp_flag_config`）与宿主构造入参（embed 层，:attr:`_mcp_servers`）。
        产出条目**均携带正确 origin**，origin 恒 ∈ ``{user, project, local, embed, flag, policy}``（结构性非-plugin，
        见 :data:`~a2c_smcp.computer.settings.schema.SCOPE_ORDER`）。

        §2.5-5 要求该集合「MUST 可从当次 boot 的声明式输入重建、MUST NOT 落盘为快照」——本方法即**每次重算**、
        零持久态，天然满足。

        **与 `active_server_configs()` 的分工**（勿混）：本方法是**声明面**（谁被声明了、以何 origin）；
        ``active_server_configs()`` / ``mcp_manager.server_configs()`` 是**运行期活跃集**（谁真的挂起来了）。
        依赖预检与 wire 投影读后者（§2.5-4）；回收判据的「X 非用户声明」读前者（§4.9.1-2）。

        :param env: 环境映射（解析 user config dir），默认 ``os.environ``。
        :param cwd: project/local 锚定目录（#134），``None`` = ``os.getcwd()``。
        """
        return resolve_mcp_config(
            env=env,
            cwd=cwd,
            flag_config_path=self._mcp_flag_config,
            embed_servers=self._mcp_servers,
        )

    async def aremove_server(self, bundle_id: str, *, session: PromptSession | None = None) -> None:
        """**持久删除**一个 MCP server 声明（bundle_id → 声明名 → 删所有可写 scope）+ 运行期停摘 / Durably remove。

        对齐 rust ``remove_server``（:2038）。**破坏性变更**（#135/#137）：历史仅运行期停摘（→ 复活 footgun：人写在
        ``mcp.json`` 的 server 重启复活），现 flip 为持久删除。

        **守卫按 origin 判定，不按账本名集**（#148 / 指南 §5，取代历史 name-keyed bundled 拒删——那会误伤与某已装
        plugin bundled server 同名的用户 server）：

        1. **声明优先**：经 :meth:`resolve_mcp_declarations` 取**快照**（含 flag/embed 层），收集 ``bundle_id``
           匹配的声明名（:func:`resolve_bundle_id` 逐条比对）。
        2. **有声明 ∧ origin 可写（user/project/local）⇒ 放行**：经 :func:`remove_mcp_server` 删**所有可写 scope**
           + :meth:`aunmount_server_by_id` 停摘。删的是用户自己那条声明——即便它与某 plugin bundled server 同
           bundle_id，用户覆盖权优先（runtime-contract §2.5「用户主权」），plugin 基线保留。

           *为何 origin 可写 ⇒ 删干净*：只读 scope（embed/flag/policy）在 §2.5-3 序中**全部高于**三个可写 scope
           ⇒ origin 若是可写 scope，该名在只读层**必然无声明**（否则 origin 就会是那个更高的只读 scope）⇒ 删尽可写
           scope 即删尽该名的全部声明。
        3. **有声明 ∧ origin 只读（embed/flag/policy）⇒ 拒删**（抛 :class:`McpWriteTargetError`）：胜出的那条声明
           SDK **删不掉**（policy 企业托管 / flag 命令行文件 / embed 宿主构造入参根本不在盘上）。若仍走档 2 会
           **静默假成功**——``remove_mcp_server`` 无声可删、``aunmount`` 停摘、返回成功，而下次 boot 该声明原样复活
           （#143 正在根治的同类假成功）。故显式报错并指出真正的关停途径。
        4. **无声明 ∧ 运行期仍有该 bundle_id 活跃投影 ⇒ 拒删**（抛 :class:`McpWriteTargetError`）：它是**纯运行期
           投影**——「挂载却不落声明」的生产路径为 plugin/治理重挂（#137③）与临时 :meth:`amount_server`，均不入
           :func:`resolve_mcp_config`。durable rm 只操作声明面，对无声明的投影拒删——若属 plugin 应经
           ``plugin uninstall`` **整体**停用（单独打掉某 bundled server 产生 §2.4 禁止的半态），若属纯 transient
           应经 :meth:`aunmount_server_by_id` 停摘。**架构限制**：``origin == plugin`` 不进 resolve（结构性缺席，见
           :data:`~a2c_smcp.computer.settings.schema.SCOPE_ORDER`）故仍不可精确区分，保守拒删 = 指南 §5
           「``origin == plugin`` ∧ 无用户侧声明」的**可观测等价**（宁可拒删导向显式停用，也不越权停摘）。
        5. **无声明 ∧ 未活跃 ⇒ no-op**（无声明可删、无投影可停；``aunmount_server_by_id`` 幂等 no-op）。

        Args:
            bundle_id (str): MCP Server 唯一身份 bundle_id（协议 #18）。**入参即身份，无 name 启发式**（R4）——
                历史此处曾注「REPL ``server rm <name>`` 在缺省身份下（bundle_id = normalize(name)）以 name 寻址
                即可」，该前提**只在 name 本身已属 ``[A-Za-z0-9_-]`` 时成立**，正是 #143 静默假成功的病根，已作废。
                人机面的 ``<name|bundle_id>`` 解析见 :mod:`a2c_smcp.computer.cli.resolve`。

        Raises:
            McpWriteTargetError: 档 3（声明只存在于只读 scope）或档 4（纯运行期投影）。
        """
        env = self._resolve_env()
        # 1. 声明优先：快照解析声明名（未渲染 config，derive-on-raw 与注册边界同源）。含 flag/embed 层（§2.5-5）。
        snapshot = self.resolve_mcp_declarations(env=env, cwd=self._resolve_cwd())
        matched = {name: srv.origin for name, srv in snapshot.servers.items() if resolve_bundle_id(srv.config) == bundle_id}
        if matched:
            # 3. 胜出声明落只读 scope ⇒ 删不掉，拒删而非静默假成功（见 docstring 档 3）。
            readonly = {name: origin for name, origin in matched.items() if not is_writable_origin(origin)}
            if readonly:
                detail = ", ".join(f"{name!r} (origin={origin.value})" for name, origin in sorted(readonly.items()))
                raise McpWriteTargetError(
                    f"bundle_id={bundle_id!r} is declared in a read-only scope and cannot be durably removed: {detail}. "
                    "A 'policy' declaration is enterprise-managed (edit managed-mcp.json); a 'flag' declaration comes "
                    "from this run's '--mcp-config <file>' (drop it from that file or from the command line); an "
                    "'embed' declaration comes from the embedding host's Computer(mcp_servers=...) constructor "
                    "argument. To only stop it for this run, unmount the projection instead.",
                )
            # 2. origin 可写 ⇒ 放行：删所有可写 scope + 停摘（用户覆盖权，即便与某 bundled 同 bundle_id 亦可删）。
            for name in matched:
                remove_mcp_server(name, env=env, cwd=self._resolve_cwd())
            await self.aunmount_server_by_id(bundle_id)
            return
        # 4. 无声明 ∧ 运行期仍活跃 ⇒ plugin/治理投影，拒删、导向 plugin uninstall（origin==plugin 的可观测等价）。
        if self.mcp_manager is not None and any(resolve_bundle_id(cfg) == bundle_id for cfg in self.mcp_manager.server_configs()):
            raise McpWriteTargetError(
                f"bundle_id={bundle_id!r} has no mcp.json declaration but is active at runtime; "
                "it is a runtime-only projection (a plugin/governance mount, or an ad-hoc amount_server), "
                "not a durably-declared server—if it is plugin-provided use 'plugin uninstall' to disable the "
                "whole plugin; otherwise unmount the transient projection directly instead of removing it via mcp.json",
            )
        # 4. 无声明且未活跃 ⇒ no-op（aunmount_server_by_id 幂等：manager None 或不含该 id 时安全 no-op）。
        await self.aunmount_server_by_id(bundle_id)

    def update_inputs(self, inputs: set[MCPServerInput], *, session: PromptSession | None = None) -> None:
        """
        更新 inputs 定义，并清空解析缓存。
        Update inputs definition and clear resolver cache.

        注意：更新 inputs 只会影响后续的渲染，不会自动对已激活的配置进行重新渲染/重启。
        如需应用到已存在的服务，可结合 aadd_or_aupdate_server 重新提交配置达到热更新效果。

        :raises EnvNameCollisionError: 新池内两个 id 撞同一 env 名（#155 F4）；此时**本实例状态完全不变**。
        """
        # 拷贝而非持有入参引用：池已带「无坍缩」不变量（#155），别名会让调用方事后 `s.add(...)` 把坍缩
        # 塞进池且完全绕过校验。与 `__init__` / `add_or_update_input` 的拷贝语义对齐。
        candidate = set(inputs or set())
        # 复用传入或已有的会话，以便后续解析共享同一 Session
        # Reuse provided or existing session so subsequent resolving shares the same session
        sess = session or getattr(self._input_resolver, "session", None)
        # 先构造（坍缩在此抛，#155）、成功后再一并赋值——否则异常会留下「池已换 + resolver 是旧的」的裂开状态。
        # Construct first (collision raises here), assign only on success: keeps state intact on rejection.
        resolver = InputResolver(candidate, session=sess)
        self._inputs = candidate
        self._input_resolver = resolver
        # 清理缓存，确保后续渲染使用最新 inputs
        self._input_resolver.clear_cache()

    def add_or_update_input(self, input_cfg: MCPServerInput, *, session: PromptSession | None = None) -> None:
        """
        按 id 动态新增或更新单个 input。
        Add or update a single input by id dynamically.

        规则 Rules:
          - 以 input.id 为唯一键，存在则替换，不存在则追加
          - 重新构建 InputResolver 并清空对应缓存，确保后续渲染拿到最新值

        :raises EnvNameCollisionError: 新 id 与池内既有 id 撞同一 env 名（#155 F4）；此时**本实例状态完全不变**。
        """
        if not input_cfg or not getattr(input_cfg, "id", None):
            logger.warning("无效的 input 配置，忽略 / Invalid input config, skip")
            return

        # 在**副本**上算新池：由于 __hash__ 与 __eq__ 基于 id，先丢弃再添加可实现“更新”。
        # 用副本是为了坍缩被拒时不污染 self._inputs（#155）。
        candidate = set(self._inputs)
        candidate.discard(input_cfg)
        candidate.add(input_cfg)

        # 重新初始化解析器以应用最新定义，并清理该 id 的缓存
        sess = session or getattr(self._input_resolver, "session", None)
        # 先构造（坍缩在此抛）、成功后再一并赋值，保证拒绝路径上状态不变。
        resolver = InputResolver(candidate, session=sess)
        self._inputs = candidate
        self._input_resolver = resolver
        self._input_resolver.clear_cache(input_cfg.id)

    def remove_input(self, input_id: str, *, session: PromptSession | None = None) -> bool:
        """
        按 id 移除单个 input，返回是否删除成功。
        Remove a single input by id. Returns whether deletion happened.
        """
        if not input_id:
            return False

        # 注：此处**刻意**不做 add/update 那套「先构造再赋值」——纯删除只会减少 env 名，不可能新增坍缩
        # （#155）。这是推理结论而非疏漏，勿「顺手对齐」写出无意义代码。
        removed = False
        target = None
        for existed in self._inputs:
            if existed.id == input_id:
                target = existed
                break
        if target is not None:
            self._inputs.discard(target)
            removed = True

        # 重新初始化解析器，并清理该 id 的缓存（如果有）
        sess = session or getattr(self._input_resolver, "session", None)
        self._input_resolver = InputResolver(self._inputs, session=sess)
        self._input_resolver.clear_cache(input_id)
        return removed

    def get_input(self, input_id: str, *, session: PromptSession | None = None) -> MCPServerInput | None:
        """
        获取指定 id 的 input 定义（只读）。
        Get input definition by id (read-only).
        """
        if not input_id:
            return None
        for existed in self._inputs:
            if existed.id == input_id:
                return existed
        return None

    def list_inputs(self, *, session: PromptSession | None = None) -> tuple[MCPServerInput, ...]:
        """
        列出当前全部 inputs（不可变）。
        List all current inputs (immutable).
        """
        return tuple(self._inputs)

    # ------------------------
    # 当前 inputs 值（缓存）增删改查 / CRUD for current input values (cache)
    # ------------------------
    def get_input_value(self, input_id: str, *, session: PromptSession | None = None) -> Any | None:
        """
        中文: 获取指定 id 的当前已解析值（来自缓存）。若尚未解析，则返回 None。
        English: Get current resolved value for given id from cache. Returns None if not resolved yet.
        """
        return self._input_resolver.get_cached_value(input_id)

    def set_input_value(self, input_id: str, value: Any, *, session: PromptSession | None = None) -> bool:
        """
        中文: 设置指定 id 的当前值（写入缓存）。仅当该 id 在 inputs 定义中存在时生效，返回是否成功。
        English: Set current value for given id (write to cache). Only works if id exists in inputs; returns success.
        """
        return self._input_resolver.set_cached_value(input_id, value)

    def remove_input_value(self, input_id: str, *, session: PromptSession | None = None) -> bool:
        """
        中文: 删除指定 id 的当前缓存值，返回是否删除发生。
        English: Delete current cached value for given id. Returns whether deletion happened.
        """
        return self._input_resolver.delete_cached_value(input_id)

    def list_input_values(self, *, session: PromptSession | None = None) -> dict[str, Any]:
        """
        中文: 列出所有已解析的 inputs 当前值（缓存快照）。若无则返回空字典。
        English: List all resolved input values (cache snapshot). Returns empty dict if none.
        """
        return self._input_resolver.list_cached_values()

    def clear_input_values(self, input_id: str | None = None, *, session: PromptSession | None = None) -> None:
        """
        中文: 清空所有或指定 id 的输入值缓存。
        English: Clear all cached values or the specified id.
        """
        self._input_resolver.clear_cache(input_id)

    @restores_cancellation
    async def shutdown(self, *, session: PromptSession | None = None) -> None:
        """
        关闭计算机，关闭 MCP 服务器管理器。
        Shutdown the computer and close the MCP server manager.

        v0.2.1（#67）：先停 user 源文件 watcher（不再产生新事件），再关去抖器（丢弃挂起 emit），最后关
        MCP 管理器。Stop the file watcher, close the debouncer (drop pending emit), then the MCP manager.

        #211：``@restores_cancellation`` —— 停机链路上多处按设计吞掉 ``CancelledError``（第三方状态机的
        ``process_context``、``_close_task`` 的等待、``contextlib.suppress``），会让 ``wait_for`` /
        ``asyncio.timeout`` 因协程「正常返回」而不抛 ``TimeoutError``，嵌入宿主拿不到超时信号。装饰器在
        收尾处按**计数快照**还原本次调用期间被吞的取消。详见 :mod:`a2c_smcp.utils.cancellation`。
        """
        # #317：先闸断技能刷新——停机窗口内到达的 lifecycle 回调只标孤儿、不再调度新轮/emit。
        self._skill_refresh_stopped = True
        # 0.4.2 hotfix（#227）回补：先关闭资源刷新任务，再走统一的 manager 拆除路径。
        await self._close_resource_refresh()
        if self._skill_watcher is not None:
            self._skill_watcher.stop()
            self._skill_watcher = None
        await self._skill_debouncer.aclose()
        # #197 / #210：**先摘引用、再作废在途刷新**（照 debouncer ``aclose`` 的 closed 门语义）——停机窗口内
        # 到达的通知因 ``mcp_manager is None`` 不再调度新任务；在途任务 cancel 后 await 结算，避免其继续对已
        # 关闭的 manager 发请求（或对工具路径持锁）。仅 cancel 不置位会在 ``aclose`` 的 await 窗口里被新通知
        # 复活出一个必炸的任务；顺序也不可反转——放到 ``manager.aclose()`` 之后即变成对已销毁 client 发请求。
        manager = self.mcp_manager
        self.mcp_manager = None
        inflight = [
            task
            for task in (self._tool_refresh_task, self._resource_refresh_task, self._skill_refresh_task)
            if task is not None and not task.done()
        ]
        self._tool_refresh_task = None
        self._resource_refresh_task = None
        self._skill_refresh_task = None
        for task in inflight:
            task.cancel()
        for task in inflight:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if manager:
            await manager.aclose()
        self._active_raw.clear()  # #149：运行期活跃集销毁 → 清空 raw 投影缓存

    async def __aenter__(self) -> "Computer":
        """
        异步上下文进入方法。
        Async context enter method.

        Returns:
            Computer: 当前实例。Current instance.
        """
        await self.boot_up()
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: object | None) -> None:
        """
        异步上下文退出方法。
        Async context exit method.

        Args:
            exc_type (type[BaseException] | None): 异常类型。Exception type.
            exc_val (BaseException | None): 异常值。Exception value.
            exc_tb (object | None): 异常追踪。Exception traceback.
        """
        await self.shutdown()

    @property
    def mcp_servers(self) -> tuple[MCPServerConfig, ...]:
        """
        获取 MCP 服务器配置（不可变）。
        Get MCP server config (immutable).

        Returns:
            tuple[MCPServerConfig, ...]: 配置字典。Config dict.
        """
        return tuple(self._mcp_servers)

    def active_server_configs(self) -> tuple[MCPServerConfig, ...]:
        """运行期活跃 MCP server 配置集的**声明面 raw 投影**（``client:get_config`` wire 权威，#149 / F2 / PROTO-2）。

        Runtime-active MCP server configs projected to their **raw (un-rendered) declared form** — the authority for
        the ``client:get_config`` wire projection (#149 / F2 / PROTO-2).

        - **SET** 取 :meth:`MCPServerManager.server_configs`（运行期权威——含 boot 物化 / :meth:`amount_server` 动态挂载 /
          plugin 治理重挂项；**非**构造期死快照 :attr:`mcp_servers`——后者 CLI 空集构造下恒空，正是 #149 P0 病根）。
        - 每条 **body** 取 :attr:`_active_raw` 里的**未渲染 raw**（``${input:}`` / ``${env:}`` 字面保留、**绝不外泄已解析
          secret**，§9.1 值不离 Computer）。manager 存的是渲染后 config（供 spawn），故此处按 bundle_id join 回 raw。
        - manager 未建（pre-boot）→ 空元组（无运行期活跃集）。

        不变式：每个运行期活跃 bundle_id 必有 raw 记录（boot 与 :meth:`_amount_raw` 两挂载漏斗均登记）。若缺失
        （某挂载路径漏登记的 Bug）→ **fail-closed**：从 wire **省略**该 server（大声 WARN 可诊断），**绝不**回退渲染后
        config——那会把已解析 secret 送上「MUST 为 raw」的 wire（§9.1）。宁可 Agent 少看到一个 server，也不泄漏一把
        secret。正常路径两漏斗均登记 raw，不触发。

        区别于 :attr:`mcp_servers`（构造期快照）与 :meth:`list_mcp_servers_with_metadata`（含 pre-boot 声明回退的诊断
        视图）：本方法是**纯运行期活跃集 + raw body** 的 wire 投影，无构造期回退。
        """
        if self.mcp_manager is None:
            return ()
        out: list[MCPServerConfig] = []
        for cfg in self.mcp_manager.server_configs():
            bundle_id = resolve_bundle_id(cfg)
            entry = self._active_raw.get(bundle_id)
            if entry is None:
                # fail-closed（安全纵深）：缺 raw 记录 = 某挂载漏斗漏登记的 Bug。**省略**该 server、绝不回退 ``cfg``
                # （渲染后 config，含已解析 secret）——避免在「MUST 为 raw」的 wire 上泄漏 secret。大声 WARN 供诊断。
                # Fail-closed: omit the server rather than leak the rendered config's resolved secrets onto a raw-only wire.
                logger.warning(
                    f"active_server_configs: 运行期活跃 bundle_id={bundle_id!r} 无 raw 记录，**从 get_config 省略**该 server"
                    f"（某挂载路径未登记 raw，属 Bug；绝不回退渲染值以免 secret 外泄）/ omitting server (no raw record)",
                )
                continue
            out.append(entry.config)
        return tuple(out)

    @property
    def inputs(self) -> tuple[MCPServerInput, ...]:
        """
        获取 MCP 服务配置中的动态字段定义（不可变视图）。内部以 set 管理，返回 tuple 快照。
        Get Inputs in MCP server config (immutable view). Internally managed as a set, returns a tuple snapshot.

        Returns:
            tuple[MCPServerInput, ...]: 动态字段定义。Inputs
        """
        return tuple(self._inputs)

    async def aget_available_tools(self) -> list[SMCPTool]:
        """
        获取可用工具列表。
        Get available tools list.

        Returns:
            list[SMCPTool]: 工具列表。Tool list.
        """
        if not self.mcp_manager:
            raise RuntimeError("当前MCP Manger为空")
        # #127：服务 client:get_tools 前先刷新工具映射。MCP 运行期 tools/list_changed 时，manager 的 boot 期
        # _tool_mapping 已陈旧——available_tools() 迭代该映射键，**新增**工具不在其中永远漏掉。本方法运行于
        # socketio on_get_tools 安全上下文（非 MCP 接收循环），可安全 await 刷新（内联刷新会话级死锁见 #127）。
        # #127: refresh the tool mapping before serving get_tools; runtime tool additions are otherwise missed.
        # 🔴1（v0.5.0 审查）：经唯一出口刷新——本次提交若改变了投影，revision 在此推进（否则紧随其后的
        # list_changed 后台刷新比对得 False，这次变化就永久漏记）。
        await self._arefresh_tools_and_bump(self.mcp_manager)
        # 从 Manager 获取全部工具，携带各自归属 bundle_id（#152 D1）。
        tools = [(bundle_id, t) async for bundle_id, t in self.mcp_manager.available_tools()]

        def is_attr(v: Any) -> bool:
            """
            判断值是否为简单属性。
            Check if value is a simple attribute.

            Args:
                v (Any): 待检测值。Value to check.

            Returns:
                bool: 是否为简单属性。Whether it is simple attribute.
            """
            try:
                TypeAdapter(AttributeValue).validate_python(v)
                return True
            except Exception as e:
                logger.debug(f"非简单属性:{truncate(v)}", exc_info=e)
                return False

        def convert_tool(bundle_id: str, t: Tool) -> SMCPTool:
            """
            将 MCP 工具定义转换为 SMCP 工具定义。
            Convert MCP tool definition to SMCP tool definition.

            Args:
                bundle_id (str): 该工具所属 MCP Server 的**解析后** bundle_id（#152 D1，工具归属）。
                t (Tool): MCP 工具。MCP tool.

            Returns:
                SMCPTool: SMCP 工具。SMCP tool.
            """
            meta = {}
            if t.meta:
                for k, v in t.meta.items():
                    if not is_attr(v):
                        try:
                            # 无论是 BaseModel 还是其他复杂类型，都序列化为 JSON 字符串
                            # Serialize both BaseModel and other complex types to JSON string
                            meta[k] = json.dumps(v.model_dump(mode="json")) if isinstance(v, BaseModel) else json.dumps(v)
                        except Exception as e:
                            logger.error(f"无法序列化工具元数据{k}:{v}", exc_info=e)
                            meta[k] = str(v)
                    else:
                        meta[k] = v
            if t.annotations:
                meta["MCP_TOOL_ANNOTATION"] = json.dumps(t.annotations.model_dump(mode="json"))
            return SMCPTool(
                name=t.name,
                bundle_id=bundle_id,  # #152 D1：显式归属（解析后值，来自 available_tools 产出，非 config.bundle_id）
                description=t.description or "None",
                params_schema=t.inputSchema,
                return_schema=t.outputSchema,
                meta=meta,
            )

        mcp_tools = [convert_tool(bundle_id, t) for bundle_id, t in tools]
        return mcp_tools

    async def aexecute_tool(self, req_id: str, tool_name: str, parameters: dict, timeout: float | None = None) -> CallToolResult:
        """
        调用工具。主要通过Manager实现对MCP Server的调用，但是在此进行比如auto_apply的判断，如果有需要用户二次确认的设计，在此实现。二次确认
            的方法由初始化时注入

        Args:
            req_id (str): 请求ID
            tool_name (str): 工具名称
            parameters (str): 工具调用参数
            timeout (float | None): 超时时间限制

        Returns:
            CallToolResult: MCP协议的标准返回
        """
        if not self.mcp_manager:
            raise RuntimeError("当前MCP Manager为空")
        # 中文: 统一记录输出，保证任何返回路径都能记录历史
        # English: Unify return to ensure we always record call history
        bundle_id, tool_name = await self.mcp_manager.avalidate_tool_call(tool_name, parameters)

        ts = datetime.now(UTC).isoformat()
        success: bool = False
        error_msg: str | None = None

        try:
            # 中文: 通过 Manager 获取合并后的 ToolMeta（specific 优先，缺失字段回落 default_tool_meta）
            # English: Use Manager to get merged ToolMeta (specific overrides; fallback to default_tool_meta)
            merged_meta = self.mcp_manager.get_tool_meta(bundle_id, tool_name)

            # 中文: 仅当合并结果的 auto_apply 显式为 True 时直接执行；否则进入二次确认流程
            # English: Only execute directly if merged auto_apply is explicitly True; otherwise require confirmation
            if merged_meta is not None and merged_meta.auto_apply is True:
                result = await self._acall_tool_cancellable(req_id, bundle_id, tool_name, parameters, timeout)
            else:
                # 除非明确允许 auto_apply 否则均需要调用二次确认回调进行确认
                # Unless auto_apply is explicitly allowed, require confirm callback
                if self._confirm_callback:
                    try:
                        apply = self._confirm_callback(req_id, bundle_id, tool_name, parameters)
                    except TimeoutError:
                        # 二次确认「等待」超时（工具从未执行）：刻意**不**打 ``a2c_timeout`` 标记——协议
                        # error-handling.md「Computer 端超时」语义界定为工具**执行**超时，此处属确认等待超时，
                        # 对 Agent 等价于「普通失败」桶，故无标记。区别于下方 ``except TimeoutError`` 的执行超时分支。
                        # Confirm-callback *wait* timeout (tool never executed): intentionally NOT marked with
                        # ``a2c_timeout`` — the protocol scopes "Computer-side timeout" to tool *execution* timeout,
                        # while this is an approval-wait timeout that maps to the ordinary-failure bucket for the Agent.
                        result = CallToolResult(
                            content=[TextContent(text="当前工具需要用户二次确认是否可以调用，当前确认超时。", type="text")],
                            isError=True,
                        )
                    except Exception as e:
                        logger.error(f"工具确认回调，调用失败:{e}", exc_info=True)
                        error_msg = str(e)
                        result = CallToolResult(
                            content=[TextContent(text=f"在工具调用二次确认时发生异常，异常信息：{e}", type="text")],
                            isError=True,
                        )
                    else:
                        if apply:
                            result = await self._acall_tool_cancellable(req_id, bundle_id, tool_name, parameters, timeout)
                        else:
                            result = CallToolResult(content=[TextContent(text="工具调用二次确认被拒绝，请稍后再试", type="text")])
                else:
                    result = CallToolResult(
                        content=[
                            TextContent(
                                text="当前工具需要调用前进行二次确认，但客户端目前没有实现二次确认回调方法。请联系用户反馈此问题",
                                type="text",
                            ),
                        ],
                        isError=True,
                    )

            success = not result.isError
        except TimeoutError as e:
            # 中文: 工具执行超时（``Manager.acall_tool`` 的 ``asyncio.wait_for`` 抛 TimeoutError，经
            #   ``_acall_tool_cancellable`` 透传至此）。按协议（32eea98 / protocol#5）写入结果级
            #   ``meta.a2c_timeout``，使 Agent 能把「超时」与「普通失败 / 取消」区分开（专门分支，避免把任意异常误标超时）。
            # English: Tool execution timeout (``asyncio.wait_for`` in ``Manager.acall_tool`` raises TimeoutError,
            #   relayed here via ``_acall_tool_cancellable``). Per protocol (32eea98 / protocol#5) write result-level
            #   ``meta.a2c_timeout`` so the Agent can tell timeout apart from ordinary failure / cancellation.
            #   A dedicated branch (not the generic fallback) avoids mislabeling arbitrary errors as timeouts.
            error_msg = str(e)
            result = CallToolResult(
                content=[TextContent(text=f"工具调用超时 / Tool call timeout: {e}", type="text")],
                isError=True,
            )
            result.meta = {"a2c_timeout": True}  # 真实 meta 字段，出线 key=meta / real field, wire key ``meta``
            success = False
        except Exception as e:  # pragma: no cover
            # 中文: 兜底异常，转换为错误结果并记录
            # English: Fallback for unexpected exception; convert to error result and record
            error_msg = str(e)
            result = CallToolResult(
                content=[TextContent(text=f"调用异常: {e}", type="text")],
                isError=True,
            )
            success = False
        finally:
            # 显式取消（acancel_tool 标记本 req_id，由 _acall_tool_cancellable 吞 CancelledError 返回取消态）：
            # 历史标记为 cancelled，使「被取消」可与其它失败区分；并在此清理标记。
            # Explicit cancel: mark history as cancelled (distinguishable from other failures) and clear the marker.
            if req_id in self._cancelled_req_ids:
                self._cancelled_req_ids.discard(req_id)
                success = False
                error_msg = error_msg or "cancelled"
            await self._append_tool_history(
                {
                    "timestamp": ts,
                    "req_id": req_id,
                    "server": bundle_id,
                    "tool": tool_name,
                    "parameters": parameters,
                    "timeout": timeout,
                    "success": success,
                    "error": error_msg,
                },
            )

        return result

    async def _acall_tool_cancellable(
        self,
        req_id: str,
        bundle_id: str,
        tool_name: str,
        parameters: dict,
        timeout: float | None,
    ) -> CallToolResult:
        """中文: 将 ``Manager.acall_tool`` 包装为「可被 :meth:`acancel_tool` 中断」的在途任务（#96）。

        - 在 ``_inflight_tool_tasks[req_id]`` 登记承载任务；
        - 若经 :meth:`acancel_tool` 显式取消（``req_id`` 入 ``_cancelled_req_ids`` 且**外层协程自身未被取消**）：
          吞掉 ``CancelledError`` 并返回取消态 ``CallToolResult(isError=True)``（即成为原 ``client:tool_call`` 的 ack）；
        - 若**外层协程自身**被取消（连接断开 / teardown）：确保承载任务退场后向上重抛，绝不伪装成结果；
        - 任何路径 ``finally`` 都清理注册表与取消标记。

        判别器：``asyncio.current_task().cancelling()``（外层是否被取消）AND ``req_id in _cancelled_req_ids``
        （是否本 req_id 被显式取消）双重确认才吞，杜绝把真实外层取消误判为取消态结果。

        取消语义边界：``inner.cancel()`` 取消承载任务，会经 ``base_client.call_tool`` best-effort 向远端补发 MCP
        ``notifications/cancelled``（见 :meth:`~a2c_smcp.computer.mcp_clients.base_client.BaseMCPClient._emit_mcp_cancelled`，
        #96 最后一公里）。但远端是否真正停止执行**仍不保证**——MCP 取消为**协作式**，server 可忽略该通知并跑完。即 Agent
        能迅速拿到取消态响应，远端通常被中断，但不作硬保证。

        English: Wrap ``Manager.acall_tool`` as a cancellable in-flight task so ``notify:tool_call_cancel`` can
        interrupt it (#96). Explicit cancel → swallow & return a cancelled result; outer-coroutine cancel →
        re-raise after teardown; always clean up the registry. The discriminator combines
        ``current_task().cancelling()`` with the ``_cancelled_req_ids`` marker. Cancelling the task makes
        ``base_client.call_tool`` best-effort emit MCP ``notifications/cancelled`` to the remote
        (see ``BaseMCPClient._emit_mcp_cancelled``); whether the REMOTE server actually stops is still NOT
        guaranteed (MCP cancellation is cooperative — the server may ignore it).
        """
        if self.mcp_manager is None:
            raise RuntimeError("当前MCP Manager为空")
        inner: asyncio.Task[CallToolResult] = asyncio.ensure_future(
            self.mcp_manager.acall_tool(bundle_id, tool_name, parameters, timeout),
        )
        self._inflight_tool_tasks[req_id] = inner
        try:
            return await inner
        except asyncio.CancelledError:
            current = asyncio.current_task()
            outer_cancelled = bool(current is not None and current.cancelling())
            if not outer_cancelled and req_id in self._cancelled_req_ids:
                # 显式工具取消：吞掉异常并返回取消态结果 / explicit tool cancel: swallow & return cancelled result
                # 协议已标准化取消 ack（a2c-smcp-protocol 32eea98 / protocol#5）：在结果级 ``meta`` 写入
                # ``a2c_cancelled``（MUST）+ ``a2c_cancel_reason``（SHOULD，本路径仅经 ``acancel_tool`` ↔
                # ``notify:tool_call_cancel`` 触达，语义恒为 agent 请求），使 Agent 能区分「取消 / 超时 / 普通失败」。
                # Protocol-standardized cancel ack (a2c-smcp-protocol 32eea98 / protocol#5): write result-level
                # ``meta`` markers ``a2c_cancelled`` (MUST) + ``a2c_cancel_reason`` (SHOULD; this path is only
                # reached via ``acancel_tool`` ↔ ``notify:tool_call_cancel``, so the reason is always agent-requested)
                # so the Agent can distinguish cancellation from timeout / ordinary failure.
                # 经 ``.meta`` 属性赋值写入真实 meta 字段（出线默认 dump→key=meta），与 Manager 透传 A2C_TOOL_META 同构。
                # Set via the ``.meta`` attribute (real field; default dump → wire key ``meta``), mirroring how the
                # Manager carries ``A2C_TOOL_META``. NB: passing ``meta=`` to the ctor would land in ``extra`` (alias
                # is ``_meta``) and leave ``result.meta`` None.
                cancelled_result = CallToolResult(
                    content=[TextContent(text="工具调用已被取消 / Tool call cancelled", type="text")],
                    isError=True,
                )
                cancelled_result.meta = {"a2c_cancelled": True, "a2c_cancel_reason": "agent_requested"}
                return cancelled_result
            # 外层协程自身被取消：确保承载任务退场后向上传播 / outer cancellation: ensure teardown then re-raise
            if not inner.done():
                inner.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await inner
            raise
        finally:
            # 仅清理在途任务注册表；``_cancelled_req_ids`` 标记留给 :meth:`aexecute_tool` 的 finally 读取后清理，
            # 以便历史能区分「被取消」与其它失败（见 aexecute_tool）。
            # Only clear the in-flight registry here; the ``_cancelled_req_ids`` marker is read & cleared by
            # aexecute_tool's finally so history can distinguish "cancelled" from other failures.
            self._inflight_tool_tasks.pop(req_id, None)

    async def acancel_tool(self, req_id: str) -> bool:
        """中文: 取消一个在途工具调用（响应 ``notify:tool_call_cancel``，#96）。

        Args:
            req_id (str): 被取消的请求 ID（``AgentCallData.req_id``）。

        Returns:
            bool: ``True`` 表示已对一个在途任务请求取消；``False`` 表示该 ``req_id`` 未知或已完成（幂等 no-op）。

        English: Cancel an in-flight tool call (handles ``notify:tool_call_cancel``). Returns ``False`` as an
        idempotent no-op when ``req_id`` is unknown or already finished.

        说明：取消承载任务后会向远端 best-effort 补发 MCP ``notifications/cancelled``，但远端是否真正停止**仍不保证**
        （MCP 取消为协作式，server 可忽略；详见 :meth:`_acall_tool_cancellable`）。
        Note: cancelling the task best-effort emits MCP ``notifications/cancelled`` to the remote, but whether the
        remote actually stops is still NOT guaranteed (cooperative cancellation; see :meth:`_acall_tool_cancellable`).
        """
        task = self._inflight_tool_tasks.get(req_id)
        if task is None or task.done():
            return False
        self._cancelled_req_ids.add(req_id)
        task.cancel()
        return True

    async def get_resources(self, mcp_server: str, cursor: str | None = None) -> tuple[list[Resource], str | None]:
        """
        中文: 单页透传指定 MCP Server 的 `resources/list`，供 v0.2 `client:get_resources` 使用。
        英文: Single-page transparent forward of a server's `resources/list`, for v0.2 `client:get_resources`.

        Computer 仅作透传层：不做 scheme / 元数据过滤、不做跨 Server 聚合；翻页由调用方通过 cursor 控制。
        Computer is a transparent layer: no scheme/metadata filtering, no cross-server aggregation;
        pagination is caller-driven via cursor.

        Args:
            mcp_server (str): 目标 MCP Server 的 bundle_id（= get_config servers 字典 key，协议 #18）/ Target server bundle_id.
            cursor (str | None): MCP 标准翻页游标；首次传 None / MCP pagination cursor; None for first page.

        Returns:
            tuple[list[Resource], str | None]: (本页资源, 下一页游标——None 表示末页) /
                (resources on this page, next cursor — None when last page).

        Raises:
            RuntimeError: MCP Manager 尚未初始化 / MCP Manager not initialized.
            MCPServerNotFoundError: mcp_server 未注册（→ 处理器映射 4014）/ not registered (→ handler maps 4014).
            MCPCapabilityNotSupportedError: 未声明 `resources` 能力（→ 处理器映射 4015）/
                `resources` capability not declared (→ handler maps 4015).
        """
        if not self.mcp_manager:
            raise RuntimeError("当前MCP Manager为空 / MCP Manager is not initialized")
        return await self.mcp_manager.list_resources(mcp_server, cursor)

    # ------------------------
    # SKILL 通道委托 / SKILL channel delegation (v0.2.1, #66)
    # 协议依据 / Protocol: skill.md §6 / §9；设计 / Design: §5.1
    # ------------------------
    @property
    def skill_registry(self) -> SkillRegistry:
        """name → A2CSkillRef 物化索引（``client:get_skills`` / ``get_skill`` / ``get_blob`` 经此解析）。

        The materialized name → A2CSkillRef index consumed by the SKILL channel handlers.
        """
        return self._skill_registry

    @property
    def skill_home(self) -> Path:
        """SKILL Home 绝对根（``boot_up`` 解析；未启动时按 env 解析链兜底并缓存）/ SKILL Home root。

        CLI marketplace / skill 命令经此取物化根（``known_marketplaces.json`` / ``installed_plugins.json`` /
        ``marketplace/<name>/`` clone 树所在）。
        """
        if self._skill_home is None:
            self._skill_home = self._resolve_skill_home()
        return self._skill_home

    def mark_skills_dirty(self) -> None:
        """标记 SKILL 集合变更 → 去抖器在窗口内合并触发单次 ``emit_update_skills``（CLI marketplace 变更后调）。

        Mark the SKILL set dirty so the debouncer coalesces a single emit (called after CLI marketplace mutations).
        """
        self._skill_debouncer.mark_dirty()

    def _settings_axes(self) -> "SettingsAxes":
        """本实例的 settings **原始轴**（#296，与 :meth:`_resolve_declared_settings` 同源）。

        REPL 的 marketplace 引用守卫与治理恢复视图必须看到同一五层视图（user/project/local/flag/policy）；
        两处各自拼装会重演 #296 的漂移（flag / policy 层漏接）。policy 在此按本实例 env 现解析
        （与 :meth:`_resolve_declared_settings` 原有行为一致）。
        The instance's raw settings axes (#296), the single source shared by governance recovery and the
        REPL marketplace reference guard. Policy is resolved against this instance's env.
        """
        from a2c_smcp.computer.settings.policy import resolve_policy_settings
        from a2c_smcp.computer.settings.scope import SettingsAxes

        env = self._resolve_env()
        return SettingsAxes(
            env=env,
            cwd=self._resolve_cwd(),
            flag_settings_path=self._flag_settings_path,
            policy_settings=resolve_policy_settings(env=env),
        )

    def _resolve_declared_settings(self) -> "ResolvedSettings":
        """治理恢复的 declared 视图（含合并 settings + per-scope 层，供 #159 Option B 审批门分叉）。

        flag scope 由 :attr:`_flag_settings_path`（CLI ``--settings <file>``）注入；
        ``None``（缺省）= 无 flag 层 settings，向后兼容。#167 子问题 3 前此项不可达。
        The declared view for governance recovery; ``flag_settings_path`` (CLI ``--settings``) is
        injected when set, ``None`` = no flag settings (backward compat). Fixed in #167 sub-issue 3.
        """
        from a2c_smcp.computer.settings.scope import resolve_settings

        axes = self._settings_axes()
        return resolve_settings(
            env=axes.env,
            cwd=axes.cwd,
            flag_settings_path=axes.flag_settings_path,
            policy_settings=axes.policy_settings,
        )

    async def reconcile_governance(
        self,
        *,
        existing_bundle_ids: Callable[[], set[str]] | None = None,
        register_server: RegisterBundledServer | None = None,
        inject_inputs: Callable[[BundledServerRecord], Awaitable[None]] | None = None,
        # 字符串注解：``ResolvedSettings`` 只在 TYPE_CHECKING 下导入（本模块无 ``from __future__ import
        # annotations``，运行时求值会 NameError；既有 ``_resolve_declared_settings`` 同款）。
        declared: "Mapping[str, Any] | ResolvedSettings | None" = None,
    ) -> GovernanceRecoveryReport:
        """
        治理启动恢复公共入口（#117/#123，协议 v0.3.0 §4.8；两 SDK 同构契约"设计 Y"）/ Governance recovery entry。

        阶段一（恒执行）：从安装意图恢复**活跃**（installed ∧ ``enabledPlugins[id] is True``，缺省翻转）plugin
        的 bundled SKILL 进当前 Registry，并重物化账本缺失的 installed pid（intent 驱动、additive-only、幂等、
        失败降级不抛——见 :mod:`~a2c_smcp.computer.settings.recovery`；``installed_disabled`` 恢复为惰性）。
        阶段二（仅当给 ``register_server``）：client 显式重挂 bundled MCP server——逐 plugin 根先
        ``inject_inputs(record)``（携归属上下文做 plugin inputs 前缀化注入，bundled server 的
        ``${input:}`` D2 渲染前置；每 plugin 根仅一次），再逐 server 经 ``register_server(config, record)``
        携归属上下文注册；**同 ``bundle_id`` 已存在 = 依赖已满足 → skip 不覆盖**（协议 §2.5-1「复用既有实例」，
        additive-only，用户配置胜）；单 server 失败 → WARN 不阻断其余。

        boot 默认（``boot_up`` 内无 hooks 调用）= skills-only：bundled MCP server 不在 boot 拉进程
        （#93 client owns MCP config），仅经 :func:`collect_enabled_bundled_servers` 可查询；重挂永远是
        client 的显式意志（CLI 为参考 client 实现，外部 GUI/client 调用同一入口）。

        :param existing_bundle_ids: 现存 server 的 **bundle_id** 集工厂（依赖已满足判定）。数据源 MUST 是
            **运行期权威配置集**（``{resolve_bundle_id(cfg) for cfg in comp.mcp_manager.server_configs()}``，
            如 :func:`~a2c_smcp.computer.cli.commands.build_mcp_callbacks`），**MUST NOT** 读构造期快照
            ``Computer.mcp_servers``——它在 CLI 下恒空（协议 §2.5-4），会把「依赖已满足」误判为「未满足」。
            ⚠️ ``None`` = **不判**，同 bundle_id 的 server 会经 ``register_server`` 覆盖既有配置——client
            重挂时**应当传入**，仅在明确无既有面的受控场景省略。
        :param register_server: 重挂回调 ``(config, record) -> Awaitable``；``None`` = skills-only。
        :param inject_inputs: plugin inputs 注入回调（入参含归属的 record）；每 plugin 根仅调一次。
        :param declared: 合并声明视图覆盖（``installedPlugins`` + ``enabledPlugins`` 两键权威；#287 起另**只读**
            ``extraKnownMarketplaces`` 作声明源诊断——override 时省略该键会让冲突诊断静默失效、report 恒空）。

            **#293 起接受三种形态**（契约，供 #294 消费）：

            - ``None`` —— 现算 user/project/local/**flag**/policy 五层视图；report 的
              :attr:`~a2c_smcp.computer.settings.recovery.GovernanceRecoveryReport.marketplace_declaration_errors`
              取自同一次解析的 ``ResolvedSettings.errors``；``per_scope_layers`` 同样取自该次解析，故
              #159 Option B 信任门（``enabled_origin``）在默认 boot 路径**照常生效**；
            - :class:`~a2c_smcp.computer.settings.scope.ResolvedSettings` —— **推荐的外部 override 形态**：
              ``.settings`` 作声明视图、``.errors`` 作声明错误来源、``.per_scope_layers`` 作 #159 Option B
              的 ``enabled_origin`` 判据。类型即载体，调用方不可能「只传视图忘传错误」——那正是 #293 要消灭
              的静默形态（如 CLI ``run_governance_remount`` 传 ``resolved_settings_with_errors(...)`` 整对象）；
            - 裸 ``Mapping`` —— 遗留形态，**不携带 settings 校验错误**（report 该字段恒空），也**没有**
              per-scope 层（``enabled_origin=None`` ⇒ 信任门不触发）。需要声明诊断或 project-origin 判据的
              调用方 MUST 改传 ``ResolvedSettings``。

            ``per_scope_layers`` 的唯一来源是「内部解析」或「传入的 ``ResolvedSettings``」；裸 ``Mapping``
            是其结构性缺席（协议 §2.5-5 明许 scope 纯推导与挂载时标记行为等价）。

            ⚠️ **手搓的 ``ResolvedSettings`` 若 ``per_scope_layers`` 为空**（该字段的默认值）**等同无
            per-scope 信息** ⇒ ``enabled_origin is None`` ⇒ **按 user/unknown 处理**（#159 Option B 信任门
            **不触发**，与裸 ``Mapping`` 同语义）。这**不是**「project-origin 免审批」的漏洞开关——它只对
            「宿主自己编了一个 ``ResolvedSettings``」成立；需要门控的宿主 MUST 传
            :func:`~a2c_smcp.computer.settings.scope.resolve_settings` 的产物（其 layers 恒为真实逐层视图）。
            该语义由 ``test_reconcile_governance_hand_rolled_resolved_settings_without_layers_skips_gate`` 钉住。
        :return: :class:`GovernanceRecoveryReport`（``remounted_servers`` 仅阶段二填充）。
        """
        # 运行时导入：本模块只在 TYPE_CHECKING 下引入该类型（无环，只为不拉重）。
        from a2c_smcp.computer.settings.scope import ResolvedSettings

        home = self.skill_home
        per_scope_layers: Mapping[SettingsScope, Mapping[str, Any]] | None = None
        settings_errors: Sequence[SettingsValidationError] = ()
        if declared is None:
            resolved = self._resolve_declared_settings()
            declared = resolved.settings
            per_scope_layers = resolved.per_scope_layers
            settings_errors = resolved.errors
        elif isinstance(declared, ResolvedSettings):
            # 用户 2026-11-22 裁决（架构师转达，本单范围内）：显式 ResolvedSettings **也取** per-scope 层。
            # 丢弃它会让 ``enabled_origin`` 恒 None ⇒ project-scope 激活的 bundled server 绕过 #159 Option B
            # 的 PENDING 信任门、被自动挂载（未决的工作区共享声明不该免批准）。rust 早已如此取。
            settings_errors = declared.errors
            per_scope_layers = declared.per_scope_layers
            declared = declared.settings
        elif isinstance(declared, Mapping):
            per_scope_layers = None
        else:
            raise TypeError(
                "reconcile_governance(declared=...) expects None, a Mapping, or "
                f"ResolvedSettings (to carry settings validation errors); got {type(declared).__name__}",
            )

        report = await recover_marketplace_skills(
            self._skill_registry, home, declared, env=self._resolve_env(), cwd=self._resolve_cwd(),
        )
        # #293（镜像 rust）：非法 `extraKnownMarketplaces` 声明被 settings 校验整条丢弃，错误只在
        # `ResolvedSettings.errors` 里。**无条件**回填——`recover_marketplace_skills` 拿到的 `declared`
        # 已过校验、无处取错误；且空安装意图时它早退，放在那里会让「无意图市场也要报」失效。
        # 与 `marketplace_source_conflicts` 正交：被丢弃的声明不在 declared 视图里，冲突检测看不到它。
        attach_marketplace_declaration_errors(report, settings_errors)
        if report.restored_skills:
            self.mark_skills_dirty()

        if register_server is None:
            return report

        existing = set(existing_bundle_ids()) if existing_bundle_ids is not None else set()
        injected_roots: set[Path] = set()
        # #208：重挂成功的 bundled server **只收集**，循环结束后经**统一批量启动器**一次启动——
        # 与单启 / ``start all`` 共享同一 Computer 级并发上限，避免恢复路径绕过上限（对齐 rust）。
        pending_starts: list[str] = []
        for record in collect_enabled_bundled_servers(
            home, declared, per_scope_layers=per_scope_layers, env=self._resolve_env(),
        ):
            # 身份 = bundle_id：按 display name 判会误伤「同名异 id」——协议 §5.6 明定其为**合法共存**，
            # MUST NOT 视为冲突；同 bundle_id 才是「依赖已满足」（§2.5-1），此时复用既有实例、不覆盖。
            bundle_id = resolve_bundle_id(record.config)
            if bundle_id in existing:
                logger.info(
                    "governance recovery: dependency satisfied for bundle_id %r (plugin %s); reusing the existing "
                    "server instead of remounting (existing wins)",
                    bundle_id,
                    record.plugin_id,
                )
                continue
            # #165 Gap B：安全层判定（Gate 1-3）——所有 server（含 plugin baseline）必经。
            # 协议 §5 item 10 条件化 + 审批门对齐指南 §2.3。
            if security_layer_check(bundle_id, settings=declared) is McpApprovalStatus.DISABLED:
                logger.info(
                    "governance recovery: bundled server %r (plugin %s) denied by security layer (Gate 1-3) — "
                    "not mounted",
                    bundle_id,
                    record.plugin_id,
                )
                continue
            # #159 Option B：信任层（Gate 4-7）——仅 project scope enabledPlugins 激活的 bundled server 进门。
            # （协议 §5 item 10 条件化 / 指南 §2.2）。受信 scope enable 的跳过信任层，直接挂载。
            # 安全层已通过（上方 security_layer_check），此处直接判信任层避免冗余 Gate 1-3 重查。
            if record.enabled_origin is SettingsScope.PROJECT:
                verdict = trust_layer_check(bundle_id, settings=declared, trusted_origin=False)
                if verdict is McpApprovalStatus.PENDING:
                    logger.info(
                        "governance recovery: bundled server %r (plugin %s) enabled by project scope — "
                        "PENDING approval, not auto-mounted (user must approve)",
                        bundle_id,
                        record.plugin_id,
                    )
                    report.pending_bundled_servers.append(record)
                    continue
                # ENABLED（用户手动加到 enabledMcpjsonServers / enableAllProject → fall through to mount）
            try:
                if inject_inputs is not None and record.install_path not in injected_roots:
                    await inject_inputs(record)
                    injected_roots.add(record.install_path)
                # #208：``register_server`` 应为**纯挂载**（CLI 参考客户端传 ``start=False``）——启动
                # 统一收在循环之后，故治理校验 / input 注入 / 挂载全部完成后才批量启动。
                await register_server(record.config, record)
            except Exception as e:  # 单 server 失败隔离 / per-server failure isolation
                # #289 终审 🔴：register 链上的渲染/校验失败可能是 ValidationError（input_value 含已解析 secret）→ 安全文本。
                logger.warning(
                    "governance recovery: failed to remount bundled server %r (plugin %s): %s",
                    bundle_id,
                    record.plugin_id,
                    exception_text(e),
                )
                continue
            existing.add(bundle_id)
            report.remounted_servers.append(bundle_id)
            pending_starts.append(bundle_id)

        # #208：治理校验、input 注入与挂载**全部完成后**，经统一批量启动器启动全部待启动 bundled
        # server（共享 Computer 级并发上限；结构化并发，非逐项独立 spawn）。best-effort 语义不变：
        # 失败仅 WARN、不阻断其余（与 register_server 失败降级铁律一致），report 不受启动结果影响。
        #
        # ⚠️ 仍受 ``auto_connect`` 约束（**非**无条件启动）：本改动只改「谁来启动、在哪一步启动」
        # （收拢到统一批量驱动），不改「是否启动」。#208 前一经 ``register_server`` → ``amount_server``
        # 的启动同样以 ``auto_connect`` 为条件，故此处必须同判——否则 ``auto_connect=False`` 的嵌入宿主
        # （单测即此形态）会突然拉起真实 MCP 进程。
        if pending_starts and self.mcp_manager is not None and self._auto_connect:
            for outcome in await self.mcp_manager.astart_clients_batch(pending_starts):
                if outcome.error is not None:
                    logger.warning(
                        "governance recovery: remounted server %r failed to start "
                        "(non-blocking; stays pending): %s",
                        outcome.bundle_id,
                        exception_text(outcome.error),
                    )
        return report

    def list_mcp_servers_with_metadata(self) -> list[McpServerWithMetadata]:
        """列出 MCP 服务器 + 归属 / 生命周期元数据（活跃 inventory，#121；#144 迁 bundle_id 主键，对齐 rust-sdk #97）。

        面向 client（如 ``tfrobot-client``）Skill / MCP tab：一次拿到「当前 Computer 有哪些 MCP server（**身份 =
        ``bundle_id``**，client 据此关联回 ``client:get_config.servers``（bundle_id 为 key）与工具
        ``{bundle_id}__{tool}``）+ 每条归谁（user vs plugin，含 marketplace / plugin / pluginId）+ 能否从普通
        MCP tab 编辑 / 启停」，**无需**读 SDK ledger、**无需**解析 plugin manifest、**无需**持内存 ownership map。
        协议依据 a2c-smcp-protocol v0.3.0 §4.8（归属 = boot 纯函数、每次可复现；enabled bundled server 进程未拉起
        也须可查询；「已启用」= installed ∧ ``enabledPlugins[id] is True``，``installed_disabled`` 不进本投影，§2.4）
        + Discussion #23 F1/F2。元数据类型见 :mod:`~a2c_smcp.computer.inventory`，**SDK-facing、不进** Agent-facing
        ``client:*`` wire。

        合并两个来源（**按 bundle_id 去重**，运行期条目优先）：

        1. 运行期活跃配置集——manager 已建时取 ``MCPServerManager.server_configs()`` 快照（构造期声明经 boot 物化项
           + ``aadd_or_aupdate_server`` 动态挂载项 + client 经 ``reconcile_governance(hooks)`` 重挂的 plugin bundled
           项，§2.5-4 运行期权威）；manager 未建（pre-boot）回退构造期 embed 声明集 ``self._mcp_servers``。
        2. ledger 派生的**已启用但尚未物化**的 plugin bundled server（boot 默认 ``register_server=None`` 后即此态）——
           补入 inventory，满足 §4.8「进程未拉起也可观测」（client 据此物化或引导 Marketplace）。

        **归属 F1 纯推导**（``managed_by``，Discussion #23 F1）：``bundle_id ∈ 非-plugin 声明面 ⇒ user，否则若被 plugin
        声明 ⇒ plugin``。「非-plugin 声明面」= :meth:`resolve_mcp_declarations`（携 ``origin``，结构性 ∈
        ``{user/project/local/embed/flag/policy}``）的 bundle_id 集。故用户自己声明的 server **永远 user 主权**（可编辑），
        **即便它与某 plugin 依赖同 ``bundle_id``**（§2.5 用户主权）——这正是 #144 纠正的旧「同名误标 plugin 只读」缺陷；
        纯运行期 transient 投影（无声明、非 bundled）落 user（无 plugin 元数据可构造 ``McpPluginOwnership``，与人机面
        :func:`~a2c_smcp.computer.cli.resolve.collect_candidates` 的 ``runtime`` 归属可观测等价）。

        结果按 ``bundle_id`` 排序（唯一全序、稳定可测；``name`` 可碰撞非全序）。**不**含运行期「进程是否已启动」状态——
        那由 ``MCPServerManager.get_server_status`` 单独提供。异 ``bundle_id`` 的同名 server 合法共存（§5.6），各自独立成条。

        .. note::
           **flag-scope 结构性差异（非 #144 缺陷）**：本方法读核心层 flag-less :meth:`_resolve_declared_settings`
           判「谁是 enabled plugin」（Computer 结构上不持 ``--settings`` flag 知识，与 rust 同构文档化），故经
           ``--settings`` flag 启用的 plugin 不在本视图；人机面 :func:`~a2c_smcp.computer.cli.resolve.collect_candidates`
           读 flag-aware 视图。此差异是核心 / CLI 边界的既有限制。
        """
        home = self.skill_home
        # F1「∃ origin != plugin 的声明」判据的 bundle_id 集 = 非-plugin 声明面（携 origin，结构性 ∈ 非-plugin：
        # durable + flag --mcp-config + embed）。与 `aremove_server` / `cli.resolve.collect_candidates` 同接缝。
        non_plugin_bundle_ids = {
            resolve_bundle_id(srv.config)
            for srv in self.resolve_mcp_declarations(env=self._resolve_env(), cwd=self._resolve_cwd()).servers.values()
        }
        # ledger 派生的已启用 bundled server（归属纯函数，与 reconcile_governance 同解析视图），**按 bundle_id 为键**（#144）。
        resolved = self._resolve_declared_settings()
        declared = resolved.settings
        bundled: dict[str, BundledServerRecord] = {
            resolve_bundle_id(record.config): record
            for record in collect_enabled_bundled_servers(
                home, declared, per_scope_layers=resolved.per_scope_layers, env=self._resolve_env(),
            )
        }

        def ownership_for(bundle_id: str) -> McpOwnership:
            # F1 纯推导：有非-plugin 声明 ⇒ user（用户主权，即便与某 plugin 依赖同 bundle_id，§2.5）；否则若被 plugin
            # 声明 ⇒ plugin；纯运行期 transient 孤儿（无 plugin 元数据可构造 McpPluginOwnership）⇒ user（同 collect_candidates
            # 的 runtime 归属可观测等价）。
            record = bundled.get(bundle_id)
            if record is not None and bundle_id not in non_plugin_bundle_ids:
                return McpPluginOwnership(marketplace=record.marketplace, plugin=record.plugin, plugin_id=record.plugin_id)
            return McpUserOwnership()

        out: list[McpServerWithMetadata] = []
        materialized: set[str] = set()

        # 来源一：运行期活跃配置集。manager 已建 = 权威（含动态挂载/重挂项；`_mcp_servers` 仅构造期声明快照，
        # 此后不回写）；未建（pre-boot）回退构造集。**按 bundle_id 去重**（no-double-open ⇒ 运行期集本就唯一）。
        active_configs = self.mcp_manager.server_configs() if self.mcp_manager is not None else tuple(self._mcp_servers)
        for cfg in active_configs:
            bundle_id = resolve_bundle_id(cfg)
            materialized.add(bundle_id)
            out.append(
                McpServerWithMetadata.assemble(cfg.name, bundle_id=bundle_id, disabled=cfg.disabled, managed_by=ownership_for(bundle_id))
            )

        # 来源二：已启用但尚未物化的 bundled server（bundle_id 不在运行期集 → 补入；§4.8 可观测）。
        for bundle_id, record in bundled.items():
            if bundle_id not in materialized:
                out.append(
                    McpServerWithMetadata.assemble(
                        record.config.name, bundle_id=bundle_id, disabled=record.config.disabled, managed_by=ownership_for(bundle_id)
                    )
                )

        out.sort(key=lambda entry: entry.bundle_id)
        return out

    # ── #184 正交运行时状态 / Orthogonal runtime status ──────────────────────────

    def get_server_runtime_statuses(self) -> list[MCPServerRuntimeStatus]:
        """获取 MCP Server 正交运行时状态快照（纯内存读取） / Orthogonal runtime status snapshot.

        **不依赖 async / 不发起 MCP RPC**——仅读取 manager 的内存态。

        Returns:
            list[MCPServerRuntimeStatus]: 每个已注册 server 的正交状态；
            若 manager 未初始化则返回空列表。
        """
        if self.mcp_manager is None:
            return []
        return self.mcp_manager.get_server_runtime_statuses()

    # ── #179 公共 OAuth facade（签名对齐 Rust Computer；宿主持有 callback） ──────

    def with_oauth_credential_store(self, store: OAuthCredentialStore) -> "Computer":
        """注入 OAuth 凭据存储（builder，返回 self） / Inject the OAuth credential store (builder).

        默认进程内 :class:`InMemoryOAuthCredentialStore`；跨进程恢复（Sub 4）由宿主
        注入持久化实现。须在 :meth:`boot_up` 之前调用（manager 构建时透传）。

        Args:
            store: 宿主提供的凭据存储实现（load/save/delete 协议）。

        Returns:
            Computer: self（链式调用）。
        """
        self._oauth_credential_store = store
        return self

    def with_mcp_start_concurrency(self, max_concurrency: int) -> "Computer":
        """安装 Computer 级 **MCP 最大并发启动数**（构造期策略，builder，返回 self；#208）。

        单个启动、批量启动（含 CLI ``start all``）与 Plugin 治理恢复**共享同一个** Computer 级控制器，
        故任意时刻总在途启动事务数 ≤ 本值。**未配置**（缺省）= 保持既有行为：批量仍逐项串行、不新增并发。

        对齐 rust ``Computer::with_mcp_start_concurrency``——属**宿主运行时策略**（下游 tfrobot-client
        产品默认 5），不落盘、不成为用户配置。**Input 交互解析保持串行**（由 :attr:`_mcp_input_lock`
        保证：并发启动期间一次至多一个交互请求在飞）。

        须在 :meth:`boot_up` 之前调用（manager 构建时透传，与 :meth:`with_oauth_credential_store` 同约定）；
        若 manager 已存在（``amount_server`` 惰性建台 / 已 boot），则直接透传——此时若已有**任何取门尝试**
        （启动、批量启动、restart，**以及挂载/更新**——#208 起更新路径为与启动事务全序化而同过门），
        会 fail-closed 抛 ``RuntimeError``（运行期换门会让已排队者脱离新上限）。
        故标准流程是「先装策略，再 boot_up」；惰性建台（未 boot 先 mount）会锁死构造期，
        之后想改并发上限请重建 Computer/manager。

        Args:
            max_concurrency: 最大并发启动数；``0`` 按 ``1`` 处理。

        Returns:
            Computer: self（链式调用）。
        """
        self._mcp_start_concurrency = max_concurrency
        if self.mcp_manager is not None:
            self.mcp_manager.with_mcp_start_concurrency(max_concurrency)
        return self

    def _new_manager(self) -> MCPServerManager:
        """构建 MCP 管理器（boot 与惰性建台的**单一构造点**；#208 起透传并发策略）。

        / The single construction site for the manager; threads the #208 concurrency policy through.
        """
        return MCPServerManager(
            auto_connect=self._auto_connect,
            auto_reconnect=self._auto_reconnect,
            message_handler=self._on_manager_change,
            oauth_credential_store=self._oauth_credential_store,
            materializer=self._materialize_for_start,
            mcp_start_concurrency=self._mcp_start_concurrency,
            client_lifecycle_callback=self._on_mcp_client_lifecycle,
        )

    async def oauth_status(self, bundle_id: str) -> OAuthStatus:
        """查询指定 MCP Server 的 OAuth 授权状态 / Query a server's OAuth authorization status.

        Raises:
            OAuthError: ``NotConfigured``（manager 未初始化 / 未准入 / 未知 bundle）；
                ``UnsupportedTransport``（非 Streamable HTTP）。
        """
        self._require_oauth_manager()
        assert self.mcp_manager is not None
        return await self.mcp_manager.oauth_status(bundle_id)

    def create_oauth_flow(self, bundle_id: str, request: OAuthBeginRequest) -> OAuthFlow:
        """注册交互式授权 flow（**同步、无 I/O**） / Stage an interactive OAuth flow (no I/O).

        相同请求幂等返回同一 :class:`OAuthFlow` handle；不同请求 →
        ``AuthorizationAlreadyPending``。SDK 全程不开浏览器 / 不绑端口 / 不等待回调——
        :meth:`OAuthFlow.launch` 返回授权 URL + state，回调由宿主提交
        :meth:`complete_oauth` / :meth:`cancel_oauth`。

        Args:
            bundle_id: 目标 server 的 bundle_id。
            request: 宿主回调参数（redirect_uri 为宿主拥有）。

        Returns:
            OAuthFlow: 该 flow 的 handle。
        """
        self._require_oauth_manager()
        assert self.mcp_manager is not None
        return self.mcp_manager.create_oauth_flow(bundle_id, request)

    async def complete_oauth(self, bundle_id: str, callback: OAuthCallback) -> OAuthFlowOutcome:
        """提交宿主浏览器回调并等待终态结果 / Submit the host browser callback.

        Args:
            bundle_id: 目标 server 的 bundle_id。
            callback: 回调解析值（code + state + 可选 issuer）。

        Returns:
            OAuthFlowOutcome: ``authorized`` / ``terminated`` 结构化结果。
        """
        self._require_oauth_manager()
        assert self.mcp_manager is not None
        return await self.mcp_manager.complete_oauth(bundle_id, callback)

    async def cancel_oauth(self, bundle_id: str, cancellation: OAuthCancellation) -> OAuthFlowOutcome:
        """宿主取消 / AS 错误回调（按 reason 分派） / Host cancellation or provider error callback.

        Args:
            bundle_id: 目标 server 的 bundle_id。
            cancellation: 结构化取消输入（state + reason + 可选 issuer）。

        Returns:
            OAuthFlowOutcome: 结构化终态结果。
        """
        self._require_oauth_manager()
        assert self.mcp_manager is not None
        return await self.mcp_manager.cancel_oauth(bundle_id, cancellation)

    @property
    def capability_revision(self) -> int:
        """capability 轴修订计数（#185/#197，对齐 Rust ``Computer::capability_revision``）。

        两条推进路径，均经 :meth:`_bump_capability_revision` 单一出口：

        ① :meth:`clear_oauth` **实际撤回** Agent 面能力（活跃 client 退役或路由被撤回）时 +1；
           幂等重复 clear 不递增。
        ② 运行期**工具投影真实变化**（MCP ``tools/list_changed``，#197；或 ``client:get_tools`` 服务前的强制刷新
           恰好提交了新投影，v0.5.0 审查 🔴1——两者共用 :meth:`_arefresh_tools_and_bump`）时 +1 —— 判据为含 schema 的
           全字段投影比对（``manager.arefresh_tools()`` 的返回值）；重复通知而投影未变**不**推进。
           config 轴变化（durable 落盘）不在此轴（§12 R2 分账）。
        """
        return self._capability_revision

    def _bump_capability_revision(self) -> None:
        """capability 轴推进**单一出口**（#197）：OAuth 撤销与工具投影变化共用，杜绝多路径语义漂移。

        Single bump outlet for the capability axis (#197) — shared by OAuth revocation and tool-projection
        changes so the two paths cannot drift apart. 本地状态先行：调用方**不得**把它置于 Socket.IO 早退之后。
        """
        self._capability_revision += 1

    async def clear_oauth(self, bundle_id: str) -> None:
        """清除该 server 的 OAuth 授权并传播能力撤销（#185）。

        凭据 + 流程 + 状态 commit + 退役 client（manager 层），随后**仅当有实际能力变化**
        （``capability_changed``）时：bump :attr:`capability_revision` + 经 Socket.IO 发射
        ``server:update_tool_list``（Server 广播 ``notify:update_tool_list`` → Agent 重拉工具
        列表，被清除 server 的工具即时从 Agent 可见面消失）。重复 clear 已清除的 bundle =
        ``capability_changed=False`` → 不 bump、不广播（幂等）。

        传播失败不吞：bump 为本地状态必然发生；emit 失败记 ERROR 日志（与
        ``_on_manager_change`` 的 ToolListChanged 上报同姿态）。

        Args:
            bundle_id: 目标 server 的 bundle_id。
        """
        self._require_oauth_manager()
        assert self.mcp_manager is not None
        capability_changed = await self.mcp_manager.clear_oauth(bundle_id)
        if not capability_changed:
            return
        self._bump_capability_revision()
        client = self.socketio_client
        if client is None:
            logger.debug("Socket.IO 客户端不存在或已释放，忽略能力撤销上报")
            return
        try:
            # 直接通过事件常量发送（工具列表更新；发送/补发判据在 emit_update_tool_list 内，#223）
            await client.emit_update_tool_list()
        except Exception:
            logger.error("上报能力撤销（工具变更）失败", exc_info=True)

    def _require_oauth_manager(self) -> None:
        """facade 前置守卫：manager 未初始化（boot 前）→ ``NotConfigured``（Rust 语义）。"""
        if self.mcp_manager is None:
            raise OAuthError(
                OAuthErrorCode.NotConfigured,
                "OAuth has not been admitted for this server",
            )

    def get_skills(self) -> list[A2CSkillRef]:
        """当前已安装且可用 SKILL（排除孤儿；不排序、不去重）—— ``client:get_skills`` 数据源。

        Active installed SKILLs (orphans excluded; unsorted, undeduped) — source for client:get_skills.
        """
        return self._skill_registry.active_refs()

    def get_skill_ref(self, name: str) -> A2CSkillRef | None:
        """O(1) 活跃精确解析 ``name`` → :class:`A2CSkillRef`（孤儿 / 未注册 → ``None``）。

        这是 name→包根的唯一解析入口（§9.2 name 寻址防越权）。handler 据 ``None`` 回 ``4014``。
        Single name→package-root resolution entry (§9.2); handler maps ``None`` to ``4014``.
        """
        return self._skill_registry.resolve(name)

    def read_skill_resource(self, ref: A2CSkillRef, rel_path: str | None) -> SkillResourceView:
        """沙箱解析 SKILL 包内资源 → 消费字节视图（铸造期带 ``too_large`` 守卫）。

        §9.2：包根**仅**取自 ``ref["path"]``（由 Registry 经 name 解析），:func:`resolve_skill_view`
        只接受 ``root: Path``，绝不从 name / rel_path 推导 FS 路径。``total_size`` / ``sha256`` 基于
        消费字节（SKILL.md→frontmatter 剥离后 body；其它→原始字节），与 ``get_blob`` 解析期一致。

        Args:
            ref: 来自 :meth:`get_skill_ref` 的活跃 A2CSkillRef（``path`` 必为可读绝对包根）。
            rel_path: 包根内 POSIX 相对路径；``None`` / 空 → 入口 ``SKILL.md``。

        Returns:
            SkillResourceView: 消费字节视图（mime / total_size / sha256 / is_text / 切片）。

        Raises:
            SkillSandboxError: 沙箱拒绝（traversal/forbidden/not_found）或 too_large（→ handler 映射 4017）。
        """
        root = Path(ref["path"])
        return resolve_skill_view(root, rel_path, too_large_cap=self._blob_thresholds.too_large_cap)

    async def get_desktop(self, size: int | None = None, window_uri: str | None = None) -> list[Desktop]:
        """
        获取当前Computer的桌面布局信息。桌面内容由各MCP工具的特定Resources组成。
        Get the desktop layout/content by aggregating MCP window resources.

        Args:
            size (int | None): 可选，限制返回的桌面窗口组合长度；不填则返回全部。
                               Optional max number of windows to include; None for all.
            window_uri (str | None): 可选，若指定则优先获取该 URI 对应的窗口。
                                     Optional specific WindowURI to fetch; otherwise organize all.

        Returns:
            list[Desktop]: 桌面组合列表。List of Desktop strings.
        """
        if not self.mcp_manager:
            logger.warning("MCP 管理器尚未初始化，返回空桌面 / MCP manager not initialized, return empty desktop")
            return []

        # 1) 从 Manager 拉取窗口资源“及其详情”（含归属 server 的 bundle_id——desktop 按 bundle_id 分组，协议 #18）
        #    Fetch window resources WITH their details (and the owning server's bundle_id)
        windows = await self.mcp_manager.get_windows_details(window_uri)

        # 2) 读取近期工具调用历史，供组织策略使用
        #    Read recent tool call history for organizing policy
        history = await self.aget_tool_call_history()

        # 3) 调用抽象组织函数（考虑资源详情进行组织，例如过滤无内容的窗口、按优先级等）
        #    Delegate to organizing policy (consider contents, e.g., filter empty, keep priority ordering)
        desktops = await organize_desktop(windows=windows, size=size, history=history)
        return desktops

    # ------------------------
    # 工具调用历史接口 / Tool call history APIs
    # ------------------------
    async def _append_tool_history(self, record: ToolCallRecord) -> None:
        """
        中文: 追加一条工具调用历史（保持最多10条）。协程安全。
        English: Append one tool call record (keep last 10). Coroutine-safe.
        """
        async with self._tool_call_history_lock:
            self._tool_call_history.append(record)

    async def aget_tool_call_history(self) -> tuple[ToolCallRecord, ...]:
        """
        中文: 获取只读的工具调用历史（按时间先后，最多10条）。
        English: Get read-only tool call history (chronological, up to 10).
        """
        async with self._tool_call_history_lock:
            return tuple(self._tool_call_history)
