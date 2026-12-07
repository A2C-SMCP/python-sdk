# filename: client.py
# @Time    : 2025/8/17 16:55
# @Author  : JQQ
# @Email   : jiaqia@qknode.com
# @Software: PyCharm
import asyncio
import base64
import hashlib
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeAlias, cast

from mcp.types import CallToolResult, Resource
from pydantic import TypeAdapter
from socketio import AsyncClient

from a2c_smcp import PROTOCOL_VERSION
from a2c_smcp.computer.blob import (
    HANDLE_KIND_PATH,
    BlobHandleError,
    BlobHandleInvalidError,
    decode_blob_handle,
    encode_skill_handle,
)
from a2c_smcp.computer.blob.path_resolver import PathResolveError
from a2c_smcp.computer.computer import Computer
from a2c_smcp.computer.identity import load_or_create_computer_id, reset_computer_id
from a2c_smcp.computer.mcp_clients.base_client import MCPCapabilityNotSupportedError, MCPServerNotFoundError
from a2c_smcp.computer.mcp_clients.model import GetSkillRet as GetSkillRetModel
from a2c_smcp.computer.skills import SkillNameError, SkillSandboxError, parse_skill_name
from a2c_smcp.exceptions import SMCPNamespaceError
from a2c_smcp.smcp import (
    CANCEL_TOOL_CALL_NOTIFICATION,
    GET_BLOB_EVENT,
    GET_CONFIG_EVENT,
    GET_DESKTOP_EVENT,
    GET_RESOURCES_EVENT,
    GET_SKILL_EVENT,
    GET_SKILLS_EVENT,
    GET_TOOLS_EVENT,
    JOIN_OFFICE_EVENT,
    LEAVE_OFFICE_EVENT,
    PUT_BLOB_EVENT,
    RESOLVE_PATH_EVENT,
    SMCP_NAMESPACE,
    TOOL_CALL_EVENT,
    UPDATE_CONFIG_EVENT,
    UPDATE_DESKTOP_EVENT,
    UPDATE_SKILLS_EVENT,
    UPDATE_TOOL_LIST_EVENT,
    A2CResource,
    AgentCallData,
    EnterOfficeReq,
    ErrorCode,
    ErrorPayload,
    GetBlobReq,
    GetBlobRet,
    GetComputerConfigReq,
    GetComputerConfigRet,
    GetDeskTopReq,
    GetDeskTopRet,
    GetResourcesReq,
    GetResourcesRet,
    GetSkillReq,
    GetSkillRet,
    GetSkillsReq,
    GetSkillsRet,
    GetToolsReq,
    GetToolsRet,
    LeaveOfficeReq,
    MCPServerInput,
    PutBlobReq,
    PutBlobRet,
    ResolvePathReq,
    ResolvePathRet,
    ResourceAnnotations,
    ToolCallReq,
    UpdateComputerConfigReq,
    build_bad_request_error,
    build_internal_error,
)
from a2c_smcp.smcp import (
    MCPServerConfig as SMCPServerConfigDict,
)
from a2c_smcp.utils.bundle_id import resolve_bundle_id
from a2c_smcp.utils.diagnostics import exception_text
from a2c_smcp.utils.handshake import (
    DEFAULT_HANDSHAKE_TRANSPORTS,
    HANDSHAKE_CONNECT_ERRORS,
    apply_polling_first_guard,
    build_handshake_url,
    build_protocol_version_error,
    extract_4008_payload,
)
from a2c_smcp.utils.logger import get_logger
from a2c_smcp.utils.office import (
    OFFICE_JOIN_TIMEOUT,
    OFFICE_REJOIN_RETRY_BUDGET,
    is_validation_rejection,
    parse_join_ack,
    parse_leave_ack,
    rejoin_retry_delay,
)
from a2c_smcp.utils.reconnect import (
    adisconnect_aborting_reconnect,
    forget_finished_reconnect_task,
    translate_reconnect_attempt_error,
)

logger = get_logger(__name__)

AuthProvider: TypeAlias = Callable[[], Awaitable[dict[str, Any]]]
"""
动态 auth provider 类型别名（#200 方案 C）/ Dynamic auth provider type alias (#200 plan C).

零参 **async** callable，返回通用、可序列化的 Socket.IO auth dict，
供 ``SMCPComputerClient.connect(url, auth_provider=...)`` 注入。
Zero-arg **async** callable returning a generic, serializable Socket.IO auth dict,
injected via ``SMCPComputerClient.connect(url, auth_provider=...)``.

原生透传语义 / Native passthrough semantics (zero SDK machinery):
  - python-socketio 在**每次握手**（首连 + 每次自动重连尝试）都会 ``await`` 重新求值 →
    轮换短期凭证无需拆除健康连接 / re-evaluated by python-socketio at EVERY handshake
    (first connect + every auto-reconnect attempt) — rotate short-lived credentials
    without tearing down healthy connections;
  - provider 异常表现为连接失败，重试节奏沿用 socketio 有界重试，瞬时失败可自愈 /
    provider exceptions surface as connection failure; bounded socketio retry applies,
    transient failures self-heal on the next attempt;
  - 同步 callable 亦被原生路径接受（推荐 async）/ sync callables are also accepted by the
    native path (async is recommended).

Provider 契约（务必遵守）/ Provider contract (must follow):
  - 异常**不得内嵌 secret**——engineio 会对 provider 异常打印 traceback（上游限制，跟踪 #201）/
    exceptions MUST NOT embed secrets (engineio logs their traceback; upstream limitation #201);
  - 无超时保障：provider 永不返回会无限挂起握手（上游缺陷，跟踪 #201）/
    no timeout guarantee: a never-returning provider hangs the handshake (upstream defect #201);
  - SDK 不持久化、不打印 auth payload / the SDK never persists or logs the auth payload.
"""


def _to_a2c_resource(res: Resource) -> A2CResource:
    """
    中文: 将 MCP ``Resource`` 映射为 A2C 协议层 ``A2CResource``（snake_case mirror）。
    英文: Map an MCP ``Resource`` to the A2C protocol ``A2CResource`` (snake_case mirror).

    映射协议固定的 ``A2CResource`` 子集（``annotations`` 内含 ``audience`` /
    ``priority`` / ``last_modified``）：仅做 camelCase→snake_case 字段名规整，
    不按 scheme 或内容做过滤丢弃；MCP ``Resource.title`` / ``icons`` 按 v0.2
    规范故意不纳入（A2CResource 字段集固定，非内容过滤）。
    Maps the protocol-fixed ``A2CResource`` subset; camelCase→snake_case key
    normalization only, no scheme/content-driven dropping. MCP ``Resource.title``
    / ``icons`` are intentionally omitted per the v0.2 spec (fixed field set).
    协议依据 / Protocol: a2c-smcp-protocol data-structures.md#A2CResource。
    """
    a2c: A2CResource = {"uri": str(res.uri), "name": res.name}
    if res.description is not None:
        a2c["description"] = res.description
    if res.mimeType is not None:
        a2c["mime_type"] = res.mimeType
    if res.size is not None:
        a2c["size"] = res.size
    if res.annotations is not None:
        ann: ResourceAnnotations = {}
        if res.annotations.audience is not None:
            ann["audience"] = list(res.annotations.audience)
        if res.annotations.priority is not None:
            ann["priority"] = res.annotations.priority
        # last_modified：协议 ResourceAnnotations 已声明；防御式读取，兼容当前/未来 MCP 版本
        # last_modified: declared by protocol ResourceAnnotations; defensive getattr
        # so it works whether or not the installed MCP Annotations model carries it.
        last_modified = getattr(res.annotations, "lastModified", None)
        if last_modified is not None:
            ann["last_modified"] = last_modified
        if ann:
            a2c["annotations"] = ann
    if res.meta is not None:
        a2c["_meta"] = res.meta
    return a2c


class SMCPComputerClient(AsyncClient):
    """
    SMCP协议Computer侧的Socket.IO客户端，在创建的时候需要指定 MCPServerManager
    如果在使用Socket.IO过程中，需要实现SMCP协议，则需要使用此客户端，不能仅仅使用原生AsyncClient
    """

    def __init__(
        self,
        *args: Any,
        computer: Computer,
        namespace: str = SMCP_NAMESPACE,
        **kwargs: Any,
    ) -> None:  # noqa: E112
        """
        初始化Computer侧Socket.IO客户端
        Initialize Computer-side Socket.IO client

        Args:
            computer (Computer): 绑定的Computer实例 / Bound Computer instance
            namespace (str): Socket.IO命名空间，默认 ``/smcp`` / Socket.IO namespace, default ``/smcp``

        Note:
            #112(AS-38)：连接面鉴权走 Socket.IO ``auth`` dict（字段 ``token``）。Computer 侧的 ``auth`` dict
            由调用方在 ``connect(url, auth=...)`` 时提供（CLI 经 ``--auth`` 注入），本客户端不持有凭据、
            不构造 ``auth``。/ The connection ``auth`` dict (field ``token``) is supplied by the caller at
            ``connect(url, auth=...)`` (CLI injects via ``--auth``); this client holds no credential.
        """
        super().__init__(*args, **kwargs)
        self.computer = computer
        # 实例级握手配置 / Per-instance handshake config
        self._namespace = namespace
        # v0.5.0（protocol#64）：Computer 稳定身份（``computer_id``）的**进程内缓存**。持久化状态的
        # 物化时机是首次 :meth:`connect`（不在 ``__init__`` / import 时产生任何身份配置副作用）。
        # 跨重连复用同一值；``reset_identity()`` 只在新连接前可改。
        # Cached stable identity; materialized on first connect (never in __init__/import).
        self._computer_id: str | None = None
        # 身份物化 / 重置的互斥锁（fix-review 🟡2）：check → await → 赋值必须整体原子——
        # 否则 reset 与在途物化交错时，stale 物化结果会覆盖新身份（内存旧 / 磁盘新，新身份需重启才生效）。
        # Serializes materialization vs reset; prevents a stale load from clobbering a fresh reset.
        self._identity_lock = asyncio.Lock()
        # 将客户端以 weakref 方式绑定回 Computer，避免循环强引用
        self.computer.socketio_client = self
        self.on(TOOL_CALL_EVENT, self.on_tool_call, namespace=self._namespace)
        self.on(GET_TOOLS_EVENT, self.on_get_tools, namespace=self._namespace)
        self.on(GET_CONFIG_EVENT, self.on_get_config, namespace=self._namespace)
        self.on(GET_DESKTOP_EVENT, self.on_get_desktop, namespace=self._namespace)
        self.on(GET_RESOURCES_EVENT, self.on_get_resources, namespace=self._namespace)
        self.on(GET_BLOB_EVENT, self.on_get_blob, namespace=self._namespace)
        # v0.5.0 按路径读取（protocol#65）：blob_handle 的第三个生产者 / read-by-path (#236)
        self.on(RESOLVE_PATH_EVENT, self.on_resolve_path, namespace=self._namespace)
        # v0.4.0 上行写入通道 / upload write channel (#196)
        self.on(PUT_BLOB_EVENT, self.on_put_blob, namespace=self._namespace)
        # v0.2.1 SKILL 通道发现 / 渐进式披露 / SKILL channel discovery & progressive disclosure (#66)
        self.on(GET_SKILLS_EVENT, self.on_get_skills, namespace=self._namespace)
        self.on(GET_SKILL_EVENT, self.on_get_skill, namespace=self._namespace)
        # v0.2.1 工具调用取消 / tool_call cancellation（#96）：接收 Server 广播的 notify:tool_call_cancel，
        # 按 req_id 中断本机在途工具调用。notify:* 仅接收、不回执。
        self.on(CANCEL_TOOL_CALL_NOTIFICATION, self.on_tool_call_cancel, namespace=self._namespace)
        # ── #203 Office 成员关系：desired + generation ──────────────────────────────────────
        # ``office_id`` 语义 = **desired**（"想要加入的房间"）：传输中断且底层会自动重连时**保留**，
        # 等 namespace 重连后自动回房；显式 leave / 手工断开 / 服务端踢出 / 重连彻底放弃 / 回房失败
        # 时清空。Socket.IO 房间成员关系属于**会话**，断线重连后服务端已销毁旧会话的成员关系，故
        # 客户端必须主动重放 ``server:join_office``（协议 runtime-contract §4.5.3：reconnect MUST
        # 投影当前 desired state）。/ ``office_id`` is the *desired* membership: retained across a
        # transport drop when socketio will reconnect, cleared when it cannot be honored.
        self.office_id: str | None = None
        # ``_confirmed_office_id`` = **服务端已确认**的成员关系（#213）：只在 join 裁决为成功时写入，
        # 在退房 / 服务端踢出 / 重连彻底放弃 / 回房被拒时清空。与 ``office_id``（意图）分离是必需的——
        # join 入口会预写意图（见下），被抢占的那次 join 会把**未经确认**的房号短暂留在字段里；
        # 若拒绝回退直接取 ``office_id``，并发下就会把「从未加入过的房间」钉回状态。
        # ``_confirmed_office_id`` = the last server-confirmed membership, kept apart from the desired
        # ``office_id`` because the entry pre-write can hold an unconfirmed intent (#213).
        self._confirmed_office_id: str | None = None
        self._office_generation: int = 0
        # ``_office_session`` = **会话纪元**（#223；镜像 Agent 侧的 #217 裁决 5）：每条 socketio 会话
        # （连接）一个世代，断连钩子与 ``__disconnect_final`` 推进它。它与 ``_office_generation`` 分工：
        #   · generation ⇒ **操作抢占**（谁的最后声明生效：desired / 失败效应的去留）；
        #   · session   ⇒ **会话作废**（陈旧的「成功落账」不得跨会话复活）。
        # 一个计数器兼顾不了两件事：用 generation 守卫落账会连「同一会话内被抢占的成功」一起否掉，而
        # #213 要求那种成功必须落账（回退目标须指向最近一次真实成员变更）。断连钩子是**内联同步**触发的
        # （见下方 hooks 注释）⇒ 「ACK 已就绪、join 任务尚未恢复」与「钩子已清账」可以同拍发生，若落账不
        # 分会话，就会在断连后把已随会话销毁的房写回 ``_confirmed_office_id`` ⇒ #223 的上报判据放行一批
        # 注定被丢弃的包（且不记待补发）。
        # ``_office_session`` = the session epoch (mirrors the Agent side's #217 ruling 5): it separates
        # "operation supersession" (generation) from "session invalidation" (this counter), so a success
        # belonging to a dead session can never resurrect the membership.
        self._office_session: int = 0
        self._office_rejoin_task: asyncio.Task[None] | None = None
        self._office_op_lock = asyncio.Lock()
        # #212 自动回房的退避预算（公开可配置，默认 ``OFFICE_REJOIN_RETRY_BUDGET`` = 45s，覆盖 socket.io
        # 默认最长回收窗口）：被 ``4101``（瞬态冲突）拒绝时按 1→2→4→5…秒退避重试，预算耗尽才
        # 清空 desired 并记错误。赋值即可按部署调整（镜像 socketio 自身 ``reconnection_delay`` 的实例
        # 属性约定）；``<= 0`` 退化回单次尝试（测试与嵌入方的逃生舱）。
        # Bounded backoff budget (seconds) for the replay's transient 4101 rejections; assignable per
        # instance. <= 0 disables retrying.
        self.office_rejoin_retry_budget: float = OFFICE_REJOIN_RETRY_BUDGET
        # #223 待补发上报集合（存**事件名**，域恒为 4 个 ``server:update_*`` ⇒ 最多 4 个元素）：
        # 有入房意图但服务端尚未确认成员关系（断线窗口 / 回放在途）时，上报发不出去——直接丢掉会让房内
        # Agent 永久漏掉 config / skills / desktop 的变更（工具面靠 ``notify:enter_office`` 自动重拉自愈，
        # 这三类不会）。协议允许「未加入 Office 时记录或合并本地变化」（computer.md §2.2）⇒ 先记下来，
        # 等成员关系确立再补发（:meth:`_flush_deferred_office_updates`）。
        # 四条不变量 / Four invariants:
        #   (i) 单事件循环内读写，**无需加锁**：本客户端是 async-only，五个上报方法的所有调用点都在循环内
        #       （唯一的跨线程入口——DropIn watcher 线程——经 ``loop.call_soon_threadsafe`` 回投）；
        #       再加锁反而与不可重入的 ``_office_op_lock`` 形成锁序风险。
        #   (ii) 重复补发对接收端良性（payload 只有 ``{computer}``，对端按通知重拉）。
        #   (iii) 条目移除 = 「已交给传输层」，**不是**「服务端已收到」（engineio 未连接时静默返回；
        #        协议又禁止给这些事件加 ack ⇒ 客户端永远无法确证送达）。退房**不**清空本集合。
        #   (iv) **残留窗口**：从物理掉线到 ``_on_namespace_disconnect`` 触发之间，判据仍为真 ⇒ 走**直发**
        #        分支（不记录）：包进写队列后随垂死的传输一起丢（或 engineio 直接静默返回）——既不送达也
        #        不补发。这与「服务端已收包但因无 office_id 丢弃」同属 fire-and-forget 的固有不可知，是
        #        本判据**无法**消除的边界（要消除必须加 ack，协议禁止）；故文档/CHANGELOG 不得承诺「窗口内
        #        的变更一定不丢」，只能承诺「自本端感知断连起不丢」。
        # Residual window: between the physical drop and the disconnect hook the guard still passes, so the
        # direct path hands the packet to a dying transport — inherently unobservable without an ack.
        # Pending ``server:update_*`` event names to re-announce once membership is (re)established;
        # single-loop, lock-free, idempotent for receivers.
        self._deferred_office_updates: set[str] = set()
        # 引擎级（非协议）namespace 生命周期钩子。两个 handler 刻意写成**同步函数**：engineio 以
        # ``run_async=False`` 内联触发 'disconnect'（engineio/async_client.py:614），在其中 await 会把
        # 拆链与 ``eio.disconnect()`` 一起卡住——函数签名是"零 await"的结构性保证。
        # Engine-level namespace hooks, deliberately **sync** functions: engineio dispatches
        # 'disconnect' inline (run_async=False), where awaiting would stall the teardown.
        self.on("connect", self._on_namespace_connect, namespace=self._namespace)
        self.on("disconnect", self._on_namespace_disconnect, namespace=self._namespace)
        self.on("__disconnect_final", self._on_namespace_disconnect_final, namespace=self._namespace)

    @property
    def namespace(self) -> str:
        """
        返回当前实例使用的 Socket.IO 命名空间
        Return the Socket.IO namespace used by this instance
        """
        return self._namespace

    def _in_office(self) -> bool:
        """
        「有入房意图 ∧ 连接可用」——**CLI 的退房/改名判据**，不是上报判据。

        "Has an office intent and a live namespace" — the CLI's leave/rename guard, *deliberately
        not* the update-notification guard.

        #203：不能只看 ``office_id``——desired 在重连窗口内被刻意保留，此时 namespace 不在册，
        ``emit`` 会抛 ``BadNamespaceError``（破坏 ``Computer`` 侧记录的"未入房 → no-op"契约）。
        Since #203 the desired office survives a reconnect window, where the namespace is not
        registered and ``emit`` would raise ``BadNamespaceError``.

        #223：本判据**不代表服务端已认可成员关系**——回放在途时 desired 在、namespace 已重新在册，而
        服务端新会话尚无 ``office_id``。故 ``server:update_*`` 的上报判据另立
        :meth:`_can_emit_office_update`（多要「已确认」半）；本判据继续服务 CLI：在途窗口里用户退房仍应
        发出 ``server:leave_office`` 并清掉本地意图（否则重连后自动回房会把刚退的房又回一遍）。
        Not a proxy for server-confirmed membership: the emitters have their own guard (#223), while
        the CLI must still be able to leave mid-replay.
        """
        return self.office_id is not None and self._namespace in self.namespaces

    def _identity_env(self) -> Mapping[str, str] | None:
        """
        身份持久化使用**本 Computer 实例**的 env（``None`` = ambient ``os.environ``）。

        与 settings / mcp.json 同一 XDG 锚点：同进程两台注入不同 env 的 Computer 必须各自读写自己的
        身份文件，否则会共享同一个 ``computer-id``（SDK 自造克隆）。
        ``None``（未注入）与**非 Mapping**（异常替身）区分处理：后者显式告警后退化 ambient，绝不静默。
        The identity store follows this instance's env; a non-Mapping value is warned about (never
        silently treated the same as an explicit ``None``).
        """
        env = getattr(self.computer, "env", None)
        if env is None:
            return None
        if not isinstance(env, Mapping):
            logger.warning(
                f"Computer.env 不是 Mapping（{type(env).__name__}），身份持久化退化为 ambient os.environ",
            )
            return None
        return env

    async def _amaterialize_computer_id(self) -> str:
        """
        取本连接的稳定身份；未物化时经**线程池**加载 / 生成（single-flight，绝不阻塞事件循环）。

        调用方须在**取 ``_office_op_lock`` 之前** await 本方法：首启竞态最坏重试 1s，占着 office
        操作锁读盘会拖住退房 / 换房与回放（与 #222「锁不跨 I/O」同一纪律）。
        与 :meth:`reset_identity` 共用 ``_identity_lock``：check → await → 赋值整体互斥，
        reset 不会与在途物化交错（否则 stale 物化结果会覆盖新身份，内存旧 / 磁盘新）。
        Single-flight and mutually exclusive with reset_identity; disk I/O runs in a worker thread.
        """
        async with self._identity_lock:
            if self._computer_id is None:
                self._computer_id = await asyncio.to_thread(
                    load_or_create_computer_id,
                    env=self._identity_env(),
                )
            return self._computer_id

    async def reset_identity(self) -> str:
        """
        重置本机 Computer 稳定身份（protocol#64「换了一台新电脑」）：生成新 UUID 并原子落盘。

        **已连接（含有入房意图 / 回放在途）时拒绝**：Server 对同一 sid 的身份记录不因 leave 清除，
        同一连接内改值只会撞 ``403``；新值必须经**新连接**生效（``disconnect`` 后重新 ``connect``）。
        Refused while connected or holding an office intent: the server records the identity per
        sid and only a new connection may present the new value (otherwise 403).

        Returns:
            str: 新的小写规范 UUID。

        Raises:
            RuntimeError: 已连接或有入房意图。调用方应先 ``disconnect()`` / ``leave_office()``。
            ComputerIdentityError: 持久化文件不可写。
        """
        if self.connected or self.office_id is not None or self._confirmed_office_id is not None:
            raise RuntimeError(
                "已连接（或存在入房意图）时不能重置 Computer 身份：请先断开连接，再重置并以新连接入房"
                " / Cannot reset identity while connected or holding an office intent: disconnect first",
            )
        async with self._identity_lock:
            new_id = await asyncio.to_thread(reset_computer_id, env=self._identity_env())
            self._computer_id = new_id
        logger.info(f"Computer identity reset; new computer_id={new_id}")
        return new_id

    def _can_emit_office_update(self) -> bool:
        """
        ``server:update_*`` 的上报判据：有入房意图 ∧ 服务端**已确认**成员关系 ∧ namespace 在册。

        Protocol precondition (``computer.md`` §2.2): a Computer SHOULD emit these four events only
        *after successfully joining an office*; while not in one, local changes may be recorded or
        coalesced, but must not produce cross-room notifications.

        **已确认**半是承重的（#223）：回放在途窗口内 desired 被刻意保留（#203）、namespace 已重新在册，
        但服务端新会话尚无 ``office_id`` ⇒ 服务端按「未入房」丢弃——而这些事件是 fire-and-forget、
        协议明文禁止为其新增 ack（error-handling.md:99）⇒ 发送端**无感**，白发一批注定被丢的包只会在
        服务端留下告警噪音。**意图**半同样不可省：``join_office`` 的非校验类拒绝会清 desired 而保留
        ``_confirmed_office_id``，该态下服务端会话通常已按提交点收敛为无房（``500`` 可晚于提交）⇒ 放行
        等于**新增**一批注定被丢的包。
        The confirmed half is load-bearing (the replay window), and so is the intent half (the 500
        path clears the intent while keeping the confirmed memory).

        这不是隔离守卫：广播目标取自服务端会话状态（events.md:27），本判据只决定**发不发**。
        Not an isolation guard — the broadcast target comes from the server session; this only decides
        whether to send.
        """
        return (
            self.office_id is not None
            and self._confirmed_office_id is not None
            and self._namespace in self.namespaces
        )

    async def _emit_or_defer_office_update(self, event: str) -> None:
        """
        上报 ``server:update_*``：可发则发；发不出但有入房意图 ⇒ 记入待补发，等成员关系确立后补发。

        Emit when possible; otherwise record the category for a later flush. The protocol explicitly
        allows recording/coalescing local changes while not in an office (``computer.md`` §2.2) —
        dropping them outright would leave the room's Agents stale for config / skills / desktop
        (the tool face self-heals through ``notify:enter_office``; these three do not).

        「记」的条件是**有入房意图**：首次入房前不记（房内没有旧状态可陈旧，入房时对面本就会重拉），
        预算耗尽 / 已退房后 desired 已清也不记。
        """
        if self._can_emit_office_update():
            await self.emit(event, UpdateComputerConfigReq(computer=self.computer.name))
            return
        if self.office_id is not None:
            self._deferred_office_updates.add(event)

    async def _flush_deferred_office_updates(self) -> None:
        """
        成员关系**重新确立**（回放成功 / 显式入房成功）后，逐条补发窗口内记录的上报。

        **绝不可在持有** ``_office_op_lock`` **时调用**：补发含 ``await emit``，占着 office 操作锁会拖住
        用户的 leave/join（与 #222「状态锁不跨 RPC」同款纪律）⇒ 两个调用点都在成功路径的锁**之外**。
        Must never be called while holding ``_office_op_lock``.

        逐条独立：某条 emit 失败**不得**饿死其余类别（队首阻塞）；失败条目留在集合里，下一次成员关系确立
        再补。``except Exception`` 是刻意的——调用方之一是**无人 await** 的回放任务（异常逃出去只会变成
        「Task exception was never retrieved」），另一是 ``join_office``（补发不得给它新增异常面：其失败
        路径抛 ``RuntimeError``，而传输层异常会被原样重抛）；``CancelledError`` 属 ``BaseException``，
        照旧透传，停机收敛不被吞。
        Per-entry isolation; failures stay pending for the next confirmation; only ``Exception`` is
        caught so cancellation still propagates.
        """
        if not self._deferred_office_updates:
            return
        for event in sorted(self._deferred_office_updates):
            if not self._can_emit_office_update():
                return  # 成员关系又没了（断连 / 退房 / 新回放接管）⇒ 剩下的留待下次确立
            try:
                await self.emit(event, UpdateComputerConfigReq(computer=self.computer.name))
            except Exception as e:  # 补发是尽力而为：失败只降级为「留待下次成员关系确立」
                logger.error(f"回房后补发 {event} 失败，保留待下次成员关系确立: {e}")
                continue
            self._deferred_office_updates.discard(event)

    async def connect(
        self,
        url: str,
        *args: Any,
        auth_provider: AuthProvider | None = None,
        **kwargs: Any,
    ) -> None:
        """
        覆盖 ``AsyncClient.connect``：注入协议版本握手，使所有调用点（CLI / 交互式 / 测试）
        自动合规，无需各处重复拼接。
        Override ``AsyncClient.connect`` to inject the protocol version handshake so every
        call site (CLI / interactive / tests) is automatically compliant without duplication.

        - 协议 MUST：自动从 ``PROTOCOL_VERSION`` 常量拼接 ``a2c_version``（保留调用方既有 query）
        - 协议 §1 polling-first MUST 护栏：调用方显式 WS-only 不静默放行，强制重注入 polling-first
        - 捕获 4008 → 主动 ``disconnect()`` → 抛 :class:`ProtocolVersionError`；非 4008 保持原异常
        - #200 动态 auth（方案 C 原生透传，零新增机制）：``auth_provider`` 与静态 ``auth`` 互斥
          （同时传入 → ValueError）、非 callable → TypeError 早失败；底层每次握手（首连 + 自动重连）
          重新求值。 / #200 dynamic auth (plan C, native passthrough): ``auth_provider`` is mutually
          exclusive with static ``auth`` (ValueError), non-callable fails fast (TypeError); the
          underlying client re-evaluates it at every handshake (first connect + auto-reconnects).
        """
        # #200 方案 C：显式 auth_provider → 原生 auth 路径，零新增机制
        # #200 plan C: explicit auth_provider routed to the native auth path (no new machinery)
        if auth_provider is not None:
            # 与静态 auth 互斥（含按上游签名位置传入：url 之后第 2 个位置参数 = auth）
            # Mutually exclusive with static auth (incl. positional per upstream signature:
            # the 2nd positional arg after url is auth).
            if kwargs.get("auth") is not None or (len(args) > 1 and args[1] is not None):
                raise ValueError(
                    "auth 与 auth_provider 互斥，只能二选一 / 'auth' and 'auth_provider' are mutually exclusive; provide only one",
                )
            # 运行时防御：类型注解已保证 callable，此处拦截非类型化调用方传入的非 callable 值
            # Runtime defense: the annotation already guarantees callable; this intercepts
            # non-callable values injected by untyped callers.
            if not callable(cast(Any, auth_provider)):
                # 运行时不探测签名（对 partial/builtins 脆弱）——零参 async 由 AuthProvider 契约保证
                # The signature is not probed at runtime (fragile for partials/builtins) —
                # zero-arg async is guaranteed by the AuthProvider contract.
                raise TypeError(
                    "auth_provider 必须是 callable（零参 async 契约见 AuthProvider 文档）"
                    "/ 'auth_provider' must be a callable (zero-arg async per the AuthProvider contract)",
                )
            kwargs["auth"] = auth_provider
        # v0.5.0（protocol#64）：首次 connect 物化持久化身份（缺失即原子生成；跨重连 / 重启复用）。
        # 损坏或不可读写 ⇒ 异常直接上抛（CLI 非零退出），**绝不**以进程内临时值降级——那会让宿主的
        # 持久引用无信号地全部失效（协议 room-model.md §Computer 身份「持久化失败」）。
        # Materialize the persisted identity on first connect; corruption aborts instead of degrading.
        await self._amaterialize_computer_id()
        handshake_url = build_handshake_url(url, PROTOCOL_VERSION)
        kwargs.setdefault("transports", DEFAULT_HANDSHAKE_TRANSPORTS)
        # 协议 §1 polling-first MUST 护栏（统一接线，详见 handshake.apply_polling_first_guard）
        kwargs["transports"] = apply_polling_first_guard(kwargs.get("transports"), logger)
        logger.info(f"Connecting to SMCP server at {url} (a2c_version={PROTOCOL_VERSION})")
        # 残留的「已结束重连任务」会让本次连接之后的掉线永不自动重连（见 forget_finished_reconnect_task）
        forget_finished_reconnect_task(self)
        try:
            await super().connect(handshake_url, *args, **kwargs)
        except HANDSHAKE_CONNECT_ERRORS as e:
            # v0.5.0 审查 Y10：本次调用来自上游重连循环时，该循环**只吞** ConnectionError / ValueError——抛
            # ProtocolVersionError（或裸 RuntimeError）会让重连任务带异常死亡、``__disconnect_final`` 永不触发
            # ⇒ 入房意图永久残留。4008 ⇒ 中止重连（下一拍触发 ``__disconnect_final`` 清意图）；其它 ⇒ 规整后交还。
            # Inside socketio's reconnect loop only ConnectionError/ValueError are swallowed.
            loop_error = translate_reconnect_attempt_error(self, e, logger)
            if loop_error is e:
                raise
            if loop_error is not None:
                raise loop_error from e
            payload = extract_4008_payload(e)
            if payload is None:
                # 非协议版本错误：保持原异常 / not a version error: preserve the original exception
                raise
            # 协议 §4 MUST：先主动断开再抛异常，防止底层库自动重连触发 4008 死循环
            # Protocol §4 MUST: proactively disconnect before raising (anti reconnect-loop)
            await self.disconnect()
            raise build_protocol_version_error(payload) from e
        except Exception as e:  # noqa: BLE001 - 仅重连循环内规整；首连/宿主手工连接原样透传
            # #316（Computer 镜像）：``auth_provider`` 在**建链期**求值，可抛循环外异常类型
            # （``httpx.ConnectError`` / ``aiohttp.ClientError`` / 裸 ``OSError``）。上游重连循环只吞
            # ``ConnectionError`` / ``ValueError``，漏网异常会杀死重连任务、``__disconnect_final`` 不触发
            # ⇒ 入房意图残留。锁定 engineio 4.12.3 下该异常在处理器内被吞、暂不可达；engineio ≥4.14.0
            # 起处理器异常改重抛（见 #318），故此处与 Agent 同构预置兜底：仅当本次调用来自重连循环时，
            # 复用既有 Y10 契约规整为 ``ConnectionError``；首连 / 宿主手工连接维持原生透传。
            loop_error = translate_reconnect_attempt_error(self, e, logger)
            if loop_error is None:
                raise
            logger.warning("重连尝试失败（非连接类异常，已规整以继续有界重试）: %s", exception_text(e))
            raise loop_error from e

    async def disconnect(self) -> None:
        """
        断开连接，并**中止**进行中的自动重连（v0.5.0 审查 🔴5）。

        Disconnect, aborting an in-progress auto-reconnect.

        上游 ``AsyncClient.disconnect()`` 在重连窗口内是**空操作**：namespaces 已清空、eio 已断开，它既不发包、
        也不置 ``_reconnect_abort``、也不触发断连钩子（此刻本就不是 connected）⇒ 意图不清、重连不停，约 1 秒后
        自动回到旧房（CLI 改名路径因此留下「以新名回到旧房」的幽灵 Computer）。故本覆写在**宿主于重连窗口内
        断开**时：

        1. **先**清入房意图（与 ``__disconnect_final`` 同一份会话边界：推进 generation / 会话纪元、作废在途回房、
           清 desired 与已确认房号）——手工断开是「最后的声明」，重连哪怕在中止前抢先成功，连接钩子也看不到
           意图、不会回房；
        2. 中止重连并等其收敛；若在途那次尝试恰好成功，再真正断开。

        其余情形（已连接 / 上游在重连任务内部的自清理 / 空闲）原样走上游，见
        :func:`a2c_smcp.utils.reconnect.adisconnect_aborting_reconnect`。
        """
        await adisconnect_aborting_reconnect(self, super().disconnect, self._on_namespace_disconnect_final)

    async def emit(self, event: str, data: Any = None, namespace: str | None = None, callback: Any = None) -> None:
        """
        相较于父类方法，提供一个event校验能力，在A2C-smcp协议内，Computer客户端不允许发起 notify:* 事件与 client:* 事件

        A2C-smcp协议内：
            notify:* 事件由信令服务器发起，用于通知客户端
            client:* 事件由ComputerClient执行，一般会给出执行结果
            agent:* 事件由AgentClient执行，一般会给出执行结果
            server:* 事件由服务管理器执行，但一般不需要给出执行结果

        Args:
            event (str): 发送的事件名称
            data (Any): 发送的数据
            namespace (str | None): 命名空间
            callback (Any): 回调
        """
        if event.startswith("notify:"):
            raise ValueError("ComputerClient不允许使用notify:*事件")  # pragma: no cover
        if event.startswith("client:"):
            raise ValueError("ComputerClient不允许发起client:*事件")  # pragma: no cover
        # 未显式传入时使用实例命名空间 / Fall back to instance namespace if not provided
        effective_namespace = namespace if namespace is not None else self._namespace
        await super().emit(event, data, effective_namespace, callback)

    def _cancel_office_rejoin(self) -> None:
        """
        作废在途自动回房（**同步 cancel，不 await**）。

        Cancel any in-flight office replay without awaiting it — call sites sit on inline paths
        (engineio 的 namespace 钩子) where awaiting is not allowed.
        """
        task = self._office_rejoin_task
        self._office_rejoin_task = None
        if task is not None and not task.done():
            task.cancel()

    def _on_namespace_connect(self) -> None:
        """
        namespace (重)连接钩子：desired 仍在则调度自动回房。**必须零 await**。
        Namespace (re)connect hook: schedule the office replay when a desired office remains.

        #203：Socket.IO 房间成员关系随会话销毁，重连后新 SID 不在房间里——这里重放
        ``server:join_office`` 恢复成员关系。/ Room membership is session-scoped, so the new SID
        must replay ``server:join_office``.

        为什么甩后台任务而不是内联 await（上游时序，实测）：本钩子被 ``_handle_connect`` **内联
        await**，其返回后才会 ``_connect_event.set()``；内联等 JOIN 的 ACK 会推迟"连接完成"信号，
        且钩子内抛出的异常会让 ``set()`` 永不执行（重连周期被拖到 wait_timeout）。
        Why a detached task instead of an inline await: this hook is awaited inline by
        ``_handle_connect`` *before* ``_connect_event.set()``; an inline ack wait delays that
        signal and any exception would skip it entirely.

        守卫用 ``self._namespace in self.namespaces`` 而**不是** ``self.connected``：socketio 的
        ``connected`` 要等覆写的 ``connect()`` 返回后才置位，早于本任务第一步（实测），用它会让
        回房被静默跳过。 / Guard on the registered namespace, never on ``self.connected``: the
        latter is still False when the replay task first runs (verified empirically).
        """
        self._office_generation += 1
        self._cancel_office_rejoin()
        desired = self.office_id
        if desired is None:
            return
        self._office_rejoin_task = asyncio.create_task(self._arejoin_office(desired, self._office_generation))

    def _on_namespace_disconnect(self, reason: str | None = None) -> None:
        """
        namespace 断连钩子：按断开原因决定 desired 的去留。**必须零 await**（内联触发路径）。
        Namespace disconnect hook: decide whether the desired office survives, keyed on the reason.

        - ``transport error`` 且底层会自动重连 → **保留** desired（等重连后自动回房）；
        - 其余（手工断开 ``client disconnect`` / 服务端踢出 ``server disconnect`` / 未启用重连）
          → **清空**，下次连接不得静默回旧房间。/ Retained only for a transport error that will be
          retried; every other reason clears the intent.
        """
        self._office_generation += 1
        # #223：会话边界同时推进**会话纪元**——它才是「陈旧落账不得复活」的判据（见字段注释与
        # ``join_office`` / ``_arejoin_office`` 的落账守卫）。generation 兼顾不了这一半：它同时被
        # 用户操作推进，用它守卫会连「同一会话内被抢占的成功」一起否掉（#213 要求那种成功必须落账）。
        self._office_session += 1
        self._cancel_office_rejoin()
        # 无论哪种原因，**已确认**房号都随本次会话作废：房间成员关系属于会话（见类头注释），断开即销毁，
        # 重连后的新 SID 从未加入过该房——要重新成为成员必须靠回房重放成功（那时才重新落账）。
        # 与 desired 的差别只在下面这一支：传输中断且会自动重连时 desired **保留**（待重放），
        # 但它此时只是「意图」，不得当作「已确认」。#213
        self._confirmed_office_id = None
        if reason == self.reason.TRANSPORT_ERROR and self.reconnection:
            return
        self.office_id = None

    def _on_namespace_disconnect_final(self) -> None:
        """
        重连彻底放弃（重试次数用尽 / ``shutdown()`` 中止）→ 清空 desired。**必须零 await**。

        socketio 只在"不会再重连"时触发 ``__disconnect_final``；此时若保留旧 ``office_id``，状态会
        长期撒谎（emit 守卫放行却无连接可用）。/ ``__disconnect_final`` is socketio's only reliable
        "will not reconnect" signal; keeping the stale id past it would be a standing lie.
        """
        self._office_generation += 1
        self._office_session += 1  # #223：会话纪元（同 _on_namespace_disconnect）
        self._cancel_office_rejoin()
        self.office_id = None
        self._confirmed_office_id = None

    async def _arejoin_office(self, office_id: str, generation: int) -> None:
        """
        自动回房：在新建立的 namespace 连接上重放 ``server:join_office``；瞬态冲突按预算做**有界退避重试**。

        Replay ``server:join_office`` on the freshly re-established namespace connection (#203), retrying
        the transient conflicts within a bounded backoff budget (#212).

        结果只在 generation 仍新鲜时落到状态上：期间用户显式换房/退房（generation 前进）则整条结果
        作废——陈旧回房的失败**不得**清掉用户刚设好的房号。/ Results are applied only while the
        generation is still current, so a superseded replay can never clobber a newer office.

        **重试语义（#212）**：被 ``4101`` 拒时按 :func:`a2c_smcp.utils.office.rejoin_retry_delay`
        退避重试（预算 = ``office_rejoin_retry_budget``，默认 45s = socket.io 默认最长回收窗口），
        **退避期间放锁**（每次尝试各取一次 op-lock）；预算耗尽才清空 desired + 错误日志。其余码
        （``4106`` / ``500`` / 未知码 / 无码 / 传输层失败）**不重试**。上界 = 预算 + 一次
        ``OFFICE_JOIN_TIMEOUT``（末次尝试在预算边界上发起，其 ACK 仍等到自己的有界超时）。
        Retries only the transient 4101, releasing the op-lock between attempts; the desired office is
        cleared only when the budget is exhausted.

        **身份在一条连接内不可变**：``EnterOfficeReq`` 在循环入口**一次性构造**，N 次尝试共用同一份声明
        ——若每次重读 ``self.computer.name``，用户在退避窗口内改名（CLI 的 ``_rename_via_reconnect`` 会
        就地改 ``comp.name``）会让同一条 sid 先后声明两个名字，撞 ``403``（身份不可变）而把一次本可
        成功的恢复打成失败。/ The request is built once so every attempt declares the same identity.

        #223：成功时用**显式标记**退出循环，把「待补发上报」的补发放在 ``async with`` **之外** —— 结构上
        保证只有真正建立成员关系的那条路径会补发（其余五条 ``return`` 全部不经补发），且补发不占 office
        操作锁。/ The success path exits through an explicit flag so the deferred flush stays outside the
        critical section; every other branch returns without flushing.
        """
        request = EnterOfficeReq(
            office_id=office_id,
            role="computer",
            name=self.computer.name,
            # fix-review 🟡5：物化（磁盘 I/O）在循环入口、锁外 await 完成；循环内只复用不可变 request。
            computer_id=await self._amaterialize_computer_id(),
        )
        # #223：本轮回放所属的**会话**——成功落账前须复核（同 ``join_office``）。退避期间断连会推进
        # 会话纪元，此时这条「成功」属于已销毁的会话。
        session = self._office_session
        # 预算 = 墙钟上界（起点 = 回放起点）；``<= 0``（含负值配置）⇒ 不重试，退化回单次尝试。
        deadline = time.monotonic() + max(0.0, self.office_rejoin_retry_budget)
        attempt = 0
        joined = False
        while not joined:
            async with self._office_op_lock:
                if generation != self._office_generation or self.office_id != office_id:
                    return  # 已被更新的操作接管 / superseded by a newer operation
                if self._namespace not in self.namespaces:
                    return  # 连接又断了：交给下一次 connect 钩子 / the connection dropped again
                try:
                    result = await self.call(
                        JOIN_OFFICE_EVENT,
                        request,
                        namespace=self._namespace,
                        timeout=OFFICE_JOIN_TIMEOUT,
                    )
                except Exception as e:
                    if generation != self._office_generation or self.office_id != office_id:
                        return  # 结果已作废，不得用陈旧结果改状态
                    self.office_id = None
                    self._confirmed_office_id = None
                    logger.error(f"自动重新加入 Office 失败: {office_id} - {e}")
                    return
                verdict = parse_join_ack(result)
                if verdict.ok:
                    # 同 join_office：成功是对服务端事实的陈述，**同一会话内**不受 supersession 守卫约束
                    # （#213）；**跨会话**一律否掉（#223 的会话纪元守卫）。
                    # 另有一条不变量（#223 隔离审查的落点，现已是**纵深防御**而非唯一防线）：本任务必须是
                    # ``_office_rejoin_task``——每条抢占路径（join / leave / 断连钩子 / 新的 connect 钩子）都在
                    # **同一同步段**里先 ``_cancel_office_rejoin()`` 再改状态 ⇒ 被抢占的回放在 ``await call``
                    # 处即收到 ``CancelledError``（不属 ``Exception``，逃过下面的捕获），走不到本行；即便该
                    # 不变量被破坏，会话纪元也会挡住「跨会话」那一半（回归锁见
                    # ``test_leave_during_inflight_replay_leaves_no_phantom_confirmed`` 与
                    # ``test_join_success_after_a_session_boundary_is_not_recorded``）。
                    # Same-session supersession is ignored (server-side fact); cross-session is never
                    # recorded. The "this task IS the tracked replay" invariant is defence in depth.
                    if session == self._office_session:
                        self._confirmed_office_id = office_id
                if generation != self._office_generation or self.office_id != office_id:
                    return  # 结果已作废：除上面「已成事实」的落账外，不得改动 desired / 日志
                if verdict.ok:
                    logger.info(f"已自动重新加入 Office: {office_id}")
                    joined = True
                    break  # 补发在锁外（见方法 docstring / #223）
                delay = rejoin_retry_delay(verdict, attempt=attempt, remaining=deadline - time.monotonic())
                if delay is None:
                    self.office_id = None
                    self._confirmed_office_id = None
                    if attempt:
                        logger.warning(
                            f"自动回房重试耗尽（共 {attempt + 1} 次尝试）: {office_id} - code={verdict.code}"
                        )
                    # 带协议码：4101 是重连撞旧会话（旧会话仍占席位）的**瞬态**冲突（重试预算见
                    # ``office_rejoin_retry_budget``），无码则是「未获裁决」（形状不认识 / 空响应）。
                    logger.error(
                        f"自动重新加入 Office 被拒绝: {office_id} - code={verdict.code} {verdict.message}",
                    )
                    return
                attempt += 1
                logger.debug(
                    f"自动回房遇到瞬态冲突，{delay:.1f}s 后重试（第 {attempt} 次尝试）: "
                    f"{office_id} - code={verdict.code}"
                )
            # 退避必须在锁外：预算内逐次取/放锁（#217 补正 §三）
            await asyncio.sleep(delay)
        # 成员关系已确立：补发窗口期记录的上报（#223）。锁外调用，见 helper docstring。
        await self._flush_deferred_office_updates()

    async def join_office(self, office_id: str) -> None:
        """
        加入一个Office（Socket.IO中的Room）
        Join an Office (Room in Socket.IO)

        #203：本方法同时是"desired 意图"的声明点——入口**先同步**推进 generation 并作废在途自动回房，
        再写入 ``office_id``，最后才抢 office 操作锁。顺序不可反转：若在途回房的失败路径能清状态，
        会把这里刚写入的房号抹掉（四个 emit 守卫随之静默失效）。
        This method also declares the desired intent: the generation is advanced and any in-flight
        replay invalidated *before* the new id is written, so a superseded replay's failure path can
        never clear it.

        #213 / #214 / #212：失败时的房号去留按**失败形态**分刀（校验类拒绝不改变既有成员关系 ⇒ 客户端
        也不得清掉仍在的房间）：
          - 服务端**校验类拒绝**（``is_validation_rejection``：``400``/``403``/``4101``/``4106``，
            协议明写「校验必须先于副作用」）⇒ 回退到 ``_confirmed_office_id``（最近一次被服务端确认的
            房号，通常是旧房；从未确认过则为 ``None``）；
          - 传输层失败 / 非校验类码（``500`` 可晚于成员关系提交、未知码无法判定）/ 无码响应 ⇒ 维持清空
            语义（不臆断服务端状态）。
        回退取的是**已确认**房号而非入口快照：入口预写的意图在并发下可能属于一次「裁决被丢弃」的
        在途 join，绝不代表真实成员关系。
        #213/#212: only a *pre-commit* rejection restores the last server-confirmed office — never the
        desired field (which may be an unconfirmed pre-write from a superseded in-flight join), and never
        a code that can post-date the membership commit (``500``) or an unrecognised one.

        Args:
            office_id (str): 房间ID，在A2C-smcp协议中，OfficeID即为Socket.IO RoomID / Room ID, in A2C-smcp protocol,
                OfficeID is Socket.IO RoomID

        Raises:
            RuntimeError: 当加入房间失败时（例如重名）/ When joining room fails (e.g., duplicate name)
        """
        generation = self._office_generation + 1
        self._office_generation = generation
        # #223：本次 join 所属的**会话**——落账前必须复核（断连钩子是内联同步触发的，``await call`` 期间
        # 会话作废而 ACK 仍可能就绪 ⇒ 那条「成功」属于已销毁的会话，落账会造出 #223 判据放行的幻影态）。
        session = self._office_session
        self._cancel_office_rejoin()
        # fix-review 🟡5：身份物化是磁盘 I/O（首启竞态最坏重试 1s），必须在**取 office 操作锁之前**
        # 经线程池完成——锁内不跨 I/O（同 #222 纪律），也不阻塞事件循环。
        # Materialize before acquiring the office lock; disk I/O runs in a worker thread.
        computer_id = await self._amaterialize_computer_id()
        if generation != self._office_generation:
            # fix-review 🟡1：物化期间的断连 / 退房 / 新声明会推进 generation。此时无条件写
            # ``office_id`` 会把「已断开却残留 desired」反转回来（下次 connect 自动回旧房，违反 #203）
            # ⇒ 本 join 已被抢占：不写 desired、不发包，直接让位给更新的声明。
            # Superseded while materializing: no desired write, no wire send.
            logger.info(f"join_office 在身份物化期间被抢占，放弃本次入房: {office_id}")
            return
        # 提前设置 office_id，避免服务器广播事件时 office_id 仍为 None 的时序竞争问题
        # Set office_id before sending request to avoid race condition when server broadcasts events
        self.office_id = office_id

        try:
            # 使用 call 方法等待服务器返回结果 / Use call method to wait for server response
            async with self._office_op_lock:
                # v0.5.0 审查 Y8：有界 ACK 等待（与回房同值）——断线时 socketio 丢弃 ack 回调，默认 60s 会让
                # 本锁被占满 60s，把重连回房与退房一并卡住。/ Bounded ack wait, same as the replay.
                result = await self.call(
                    JOIN_OFFICE_EVENT,
                    EnterOfficeReq(
                        office_id=office_id,
                        role="computer",
                        name=self.computer.name,
                        computer_id=computer_id,
                    ),
                    namespace=self._namespace,
                    timeout=OFFICE_JOIN_TIMEOUT,
                )

            # 检查返回结果 / Check return result
            verdict = parse_join_ack(result)
        except Exception:
            # 失败清空 office_id —— 但仅当本次操作仍是最新意图时才清（compare-and-clear）：
            # 并发/后到的 join 或 leave 已推进 generation 时，其写入的房号不得被本次失败抹掉。
            # Compare-and-clear: a newer operation's office id must survive this failure.
            #
            # 已知语义（有意，非副作用）：若 generation 的推进来自 **断连钩子**（传输中断且会自动重连），
            # 则这里**保留** office_id = 本次声明的房号——失败的是"这一次尝试"，不是"想要在这个房间"的
            # 意图；重连后回房会重新裁决，成功即恢复、被拒才清空（#203 口径 1）。调用方看到 RuntimeError
            # 表示本次未落地，可自行重试；此时 office_id 非空**不代表**已在房间。
            # #223：判定「服务端是否已认可本会话在房」**只**看 ``_confirmed_office_id``——``_in_office()``
            # 是「有意图 ∧ 在册」，回放在途时为真而服务端会话说无房，据此放行的 ``server:update_*`` 会被
            # 丢弃（上报判据是 ``_can_emit_office_update``，多要「已确认」半）。
            # Deliberate: a disconnect-driven generation bump keeps the intent (the attempt failed,
            # not the wish to be in that room); the post-reconnect replay re-adjudicates it.
            #
            # 传输层失败（超时 / 命名空间不可用）**无法判定**服务端是否已生效 ⇒ 保守清空，不臆断房号，
            # 已确认房号一并不再可信：请求**可能已发出**（超时类确已发出；`BadNamespaceError` 类在发送前
            # 抛出，但那时会话已销毁、成员关系本就不存在）⇒ 两种情形清空都准确，而继续宣称旧房则可能撒谎。
            # 只有在「本次仍是最新意图」时才清（被断连抢占时由断连钩子负责）。
            # An inconclusive outcome invalidates the confirmed room too: the request did go out, so the
            # old membership may already be gone. Cleared only while this attempt is still current.
            if self._office_generation == generation:
                self.office_id = None
                self._confirmed_office_id = None
            raise

        if not verdict.ok:
            # 服务端给出了裁决 ⇒ **拒绝**（#214 起以 flat ErrorPayload 承载协议码）。协议 room-model.md
            # 「加入时**校验**失败 ⇒ 拒绝加入」且校验**先于副作用** ⇒ 校验类拒绝不改变既有成员关系，故此处
            # 回退到**已确认**房号，而不是清空——清空会让宿主以为「不在任何房」，与真实成员关系相反
            # （#213 的服务端修正后尤其如此：换房被拒时它仍在旧房）。
            # 判据 (#212 裁决 4)：由「顶层有没有码」收敛为 **是否校验类**——``500`` 可发生在成员关系**已提交
            # 之后**（入房广播抛错 ⇒ 服务端按提交点收敛为无房），回退会让宿主宣称仍在旧房；未知码同理
            # fail-safe。非校验类走下面「无码」的同一支：清 desired、**保留**已确认房号（本侧既有分叉，
            # 与 Agent 的「双清空」刻意不同，见 ``utils/office.py`` 的 scope note）。
            # #212: the key is now *pre-commit*, not merely code presence — a 500 can post-date the commit.
            if self._office_generation == generation:
                self.office_id = self._confirmed_office_id if is_validation_rejection(verdict) else None
            raise RuntimeError(f"加入房间失败 / Failed to join office: {verdict.message}")

        # 裁决为成功：记录服务端已确认的成员关系。**在同一会话内刻意不受 supersession 守卫约束**——
        # 成功是关于服务端**事实**的陈述：即便本次 join 已被后到操作抢占（desired 归后者），这次成员变更
        # **真实发生过**，不落账会让之后任何一次「被拒回退」指向更旧、且已失效的房号。
        # 次序安全：`call` 由 ``_office_op_lock`` 串行，且从锁释放到本行无 await ⇒ 后完成者胜，
        # 陈旧成功不会覆盖更新的真值。
        # **但跨会话必须否掉**（#223）：成员关系属于会话，断连已在 ``await call`` 期间作废了它 ⇒ 这条
        # 「成功」陈述的是一个**已不存在**的会话成员关系；落账会让 #223 的上报判据在「服务端无房」时放行
        # 一批注定被丢弃的包（且不记待补发）。用**会话纪元**而非 generation 作判据——后者同时被用户操作
        # 推进，用它守卫会连上面那种「同一会话内被抢占的成功」一起否掉（#213 明令不得）。
        # Recorded regardless of *same-session* supersession, but never across a session boundary.
        if session == self._office_session:
            self._confirmed_office_id = office_id

        # #223：成员关系已确立 ⇒ 补发窗口期记录的上报（此处已在 ``_office_op_lock`` 之外）。刻意**不加**
        # generation 守卫：与上面的落账同理，成功是关于服务端事实的陈述（被抢占时补发进的是本端刚确认
        # 的那个房，而房内 Agent 本就在等这批通知）。
        await self._flush_deferred_office_updates()

    async def leave_office(self, office_id: str) -> None:
        """
        离开一个Office（Socket.IO中的Room）

        #203：退房同时作废 desired 与在途自动回房——重连不得把用户刚退掉的房间再回一遍。
        Leaving also invalidates the desired intent and any in-flight replay.

        #223：本地意图**无条件先清**，再尽力通知服务端。此前是「先 emit 后清」——namespace 不在册时
        ``emit`` 抛 ``BadNamespaceError``，清理语句根本执行不到 ⇒ 用户（或 CLI ``socket leave``）刚退的
        房仍在本地意图里，重连后自动回房把刚退的房又回了一遍。而那种状态下服务端会话本已随连接销毁
        （没有可退的成员关系）⇒ 不发包即可，不再抛。
        The local intent is cleared unconditionally *before* the best-effort notification: the previous
        order skipped the clearing whenever the namespace was unregistered, which re-joined the room
        the user had just left after a reconnect.

        **退房是最后一句陈述**：临界区之后再清一次 ``_confirmed_office_id``。在途操作的成功落账可能晚于
        上面的首次清账——显式 ``join_office`` 的落账在**锁外**（且它不是 ``_office_rejoin_task`` ⇒ 取消链
        管不到它）：线序为 JOIN→LEAVE（服务端最后无房），若不在退房末尾再清，本地就会留下「已确认在房」
        的幻影，使 #223 的上报判据放行一批注定被丢弃的包。回放那条路靠取消（``_cancel_office_rejoin``）
        保证其锁内落账不生效，回归锁见
        ``test_leave_during_inflight_replay_leaves_no_phantom_confirmed`` /
        ``test_leave_while_explicit_join_awaits_ack_leaves_no_phantom_confirmed``。
        A leave is the last word: the confirmed office is cleared again *after* the critical section,
        because an in-flight explicit join records its success outside the lock and must not resurrect it.

        Args:
            office_id (str): 房间ID

        Raises:
            RuntimeError: 服务端拒绝退房（flat ErrorPayload，如 ``400`` / ``500``；v0.5.0 审查 Y4）。本地意图与
                已确认房号在此之前**已**清空。/ The server rejected the leave; local state is already cleared.
            Exception: 传输层失败（ACK 超时 / 等锁期间断线）原样透传。
        """
        self._office_generation += 1
        self._cancel_office_rejoin()
        self.office_id = None
        # 已确认房号随之作废：退房后再被拒的 join 不得把旧房号回退回来（#213）
        self._confirmed_office_id = None
        if self._namespace not in self.namespaces:
            # 无连接 ⇒ 服务端会话已销毁，无成员关系可退；本地意图已清，重连不会再回房。
            logger.debug(f"退房时 namespace 不在册，仅清本地意图（服务端会话已随连接销毁）: {office_id}")
            return
        try:
            async with self._office_op_lock:
                # v0.5.0 审查 Y4：``server:leave_office`` **有 ack**（协议 events.md:173：成功空 / 失败 flat
                # ErrorPayload）——等裁决而非 fire-and-forget，否则服务端拒绝（``400`` / ``500``）调用方零感知，
                # 且紧随其后的 join 可能被服务端先于 LEAVE 处理（``4106``）。本地意图已在上面无条件清空，
                # 裁决只决定「是否抛」，不回滚任何本地状态。
                # Wait for the leave verdict; the local intent is already cleared regardless of the outcome.
                result = await self.call(
                    LEAVE_OFFICE_EVENT,
                    LeaveOfficeReq(office_id=office_id),
                    namespace=self._namespace,
                    timeout=OFFICE_JOIN_TIMEOUT,
                )
        finally:
            # **退房是最后一句陈述**：锁内可能刚有在途操作的「成功落账」写回 ``_confirmed_office_id``
            # （#213 的写点刻意不受 supersession 约束），而退房比它更新 ⇒ 必须在锁外再清一次。
            # 必须放在 ``finally`` 里：等锁期间连接可能断掉（``call`` 抛 ``BadNamespaceError`` / 超时），
            # 那不改变「退房」这一陈述的效力——异常照旧透传，只是清理不得被跳过。
            # Nothing may outlive a leave: the clear is re-applied after the critical section **even if
            # the notification itself failed** (the exception still propagates).
            self._confirmed_office_id = None
        verdict = parse_leave_ack(result)
        if not verdict.ok:
            # 与显式 join 被拒同一异常族（RuntimeError）/ Same exception family as a rejected explicit join.
            raise RuntimeError(f"离开房间失败 / Failed to leave office: {verdict.message}")

    async def emit_update_config(self) -> None:
        """
        当前MCP配置更新时需要触发此事件向信令服务器推送，进而触发Agent端的配置更新

        不需要传递当前的配置参数，因为Agnet会通过其它接口进行刷新

        #223：判据见 :meth:`_can_emit_office_update`（服务端**已确认**在房才发）；发不出但有入房意图时
        记入待补发，成员关系确立后由 :meth:`_flush_deferred_office_updates` 补发。
        """
        await self._emit_or_defer_office_update(UPDATE_CONFIG_EVENT)

    async def update_config(self) -> None:
        """
        :meth:`emit_update_config` 的孪生（同 payload、同判据、同补发）——保留公开名，实现委托过去。

        #223：本方法此前**无守卫**（无条件发送），与 ``emit_update_config`` 的行为分叉；现收敛为委托，
        不再有第二条"绕过守卫"的路。/ Alias of :meth:`emit_update_config`: it used to emit
        unconditionally, diverging from the guarded twin; both now share one implementation.
        """
        await self.emit_update_config()

    async def emit_update_tool_list(self) -> None:
        """
        工具列表变更时需要触发此事件向信令服务器推送，服务端会广播 notify:update_tool_list。
        When tool list changes, emit event to server; it will broadcast notify:update_tool_list.

        #223：判据/补发同 :meth:`emit_update_config`（``server:update_*`` 四事件一族）。
        """
        await self._emit_or_defer_office_update(UPDATE_TOOL_LIST_EVENT)

    async def emit_refresh_desktop(self) -> None:
        """
        桌面刷新触发：当资源列表或资源内容变化时，通知信令服务器。服务端会广播 notify:update_desktop。
        Desktop refresh trigger: notify server when resources list/content changed; server will broadcast notify:update_desktop.

        #223：判据/补发同 :meth:`emit_update_config`。桌面类是**最需要补发的一类**——Agent 只在收到
        ``notify:update_desktop`` 时才重拉 ``client:get_desktop``（``notify:enter_office`` 只触发工具重拉）。
        """
        await self._emit_or_defer_office_update(UPDATE_DESKTOP_EVENT)

    async def emit_update_skills(self) -> None:
        """
        SKILL 集合变更（增/删/物化更新）时触发，向信令服务器推送 server:update_skills；服务端广播
        notify:update_skills，Agent 据此自动重拉 client:get_skills（与既有 notify:update_* 自动刷新一致）。
        When the SKILL set changes, emit server:update_skills; server broadcasts notify:update_skills.

        复用 UpdateComputerConfigReq（协议 events.md §server:update_skills 明确复用，不新建结构）；
        判据/补发与 :meth:`emit_update_tool_list` 一致（#223）。
        Reuses UpdateComputerConfigReq (protocol reuses it); guard and deferred flush mirror
        emit_update_tool_list (#223).

        v0.2.1（S14，#67）：本方法是 :class:`~a2c_smcp.computer.skills.debouncer.SkillEventDebouncer` 的
        **低层 emit sink**——多源 SKILL 变更（mcp ``ResourceListChanged`` / user 源文件 watcher / CLI 操作）
        统一经 ``Computer`` 持有的去抖器在 300ms 窗口内合并后调用本方法，事件处理器**不**应裸调它（设计 §8.1）。
        This is the low-level emit sink for the Computer-owned ``SkillEventDebouncer``; event handlers must
        route through the debouncer (300ms coalescing) rather than calling this directly.
        """
        await self._emit_or_defer_office_update(UPDATE_SKILLS_EVENT)

    async def on_tool_call(self, data: ToolCallReq) -> dict:
        """
        信令服务器通知计算机端，有工具调用请求

        v0.2.1 二进制旁路 / Binary sideband:
            返回前遍历 ``CallToolResult.content``，超内联预算（``BlobThresholds.inline_budget``）的
            二进制 content item 经 :meth:`Computer.mint_toolspool_handle` 写入 ``.blobspool``、清空
            内联 ``data`` / ``blob``、写 item ``_meta.a2c_blob_handle`` (+ ``a2c_total_size`` /
            ``a2c_sha256``)。小尺寸二进制原样内联；工具失败仍走 MCP ``isError``。
            Pre-return: oversize binary content items (per ``inline_budget``) are minted to
            ``.blobspool``, inline ``data`` / ``blob`` cleared, and ``_meta.a2c_blob_handle`` etc.
            written. Below-budget items inline as-is; tool failures still go via MCP ``isError``.

        协议依据 / Protocol: blob-transfer.md §5（生产者通道接入契约）+ data-structures.md
        §BlobHandle 「MCP CallToolResult content item ``_meta.a2c_blob_handle`` 旁路」.

        Args:
            data (ToolCallReq): 请求数据 / request data.

        Returns:
            dict: 工具调用结果的字典表示（JSON 可序列化，二进制旁路已铸造）.
        """
        # Server 通过 session 保证请求来自同一 office，无需在此验证 agent 与 office_id 的关系
        # Server guarantees request is from same office via session, no need to validate agent vs office_id here
        if self.computer.name != data["computer"]:
            raise SMCPNamespaceError("计算机标识不匹配")
        try:
            ret = await self.computer.aexecute_tool(
                req_id=data["req_id"],
                tool_name=data["tool_name"],
                parameters=data["params"],
                timeout=data["timeout"],
            )
            # 将 CallToolResult 转换为字典以便 JSON 序列化 / Convert CallToolResult to dict for JSON serialization
            # 注意：**禁止**传 ``by_alias=True``——协议要求结果级元数据出线 key 为顶层 ``meta``（见 data-structures.md
            # §「结果级 meta vs 子级 _meta」/ #115）。默认（按字段名）dump 才得 ``meta``；by_alias 会回退到 alias ``_meta``，
            # 破坏 Agent 对 ``meta.a2c_cancelled`` / ``a2c_timeout`` 的解析。
            # NOTE: do NOT pass ``by_alias=True`` — the protocol requires result-level metadata to wire out under the
            # top-level key ``meta`` (data-structures.md / #115). Default (by field name) dump yields ``meta``; by_alias
            # would fall back to the alias ``_meta`` and break the Agent's reading of ``meta.a2c_cancelled`` / ``a2c_timeout``.
            raw = ret.model_dump(mode="json")
            # v0.2.1 二进制旁路铸造（不动 isError 路径）/ v0.2.1 binary sideband minting (isError untouched)
            self._mint_oversize_binary_content(raw)
            return raw
        except Exception as e:
            error_result = CallToolResult(isError=True, structuredContent={"error": str(e), "error_type": type(e).__name__}, content=[])
            return error_result.model_dump(mode="json")

    async def on_tool_call_cancel(self, data: AgentCallData) -> None:
        """信令服务器广播 ``notify:tool_call_cancel``：按 ``req_id`` 中断本机在途工具调用（#96）。

        Server broadcasts ``notify:tool_call_cancel``; interrupt this Computer's in-flight tool call by ``req_id``.

        - 该通知按 office 房间广播，可能投递到房间内并未承载此 ``req_id`` 的其它 Computer——此时为无害 no-op；
        - ``notify:*`` 通知不回执（返回 ``None``），与协议一致；
        - ``AgentCallData`` 不含 ``computer`` 字段，故仅以 ``req_id`` 归属判定（在途 ``req_id`` 在本机唯一）。

        - The notification is room-broadcast and may reach Computers not running this ``req_id`` → harmless no-op;
        - ``notify:*`` returns no ack (``None``); matches the protocol;
        - ``AgentCallData`` carries no ``computer`` field, so ownership is decided solely by ``req_id``.

        Args:
            data (AgentCallData): 取消通知数据（``agent`` / ``req_id``）/ cancel notification data.
        """
        req_id = data["req_id"]
        cancelled = await self.computer.acancel_tool(req_id)
        if cancelled:
            logger.info(f"工具调用已按 notify:tool_call_cancel 中断 / cancelled in-flight tool call req_id={req_id}")
        else:
            logger.debug(f"notify:tool_call_cancel 未命中在途/已完成 req_id={req_id}，忽略 / no in-flight call, ignored")

    def _mint_oversize_binary_content(self, raw: dict) -> None:
        """遍历 ``CallToolResult`` content items，超内联预算的二进制 item 铸造 toolspool 句柄.

        Walk ``CallToolResult.content`` and mint a toolspool handle for any binary item whose
        decoded payload exceeds ``BlobThresholds.inline_budget``. Replaces inline ``data`` / ``blob``
        with ``_meta.a2c_blob_handle`` (+ ``a2c_total_size`` / ``a2c_sha256``).

        协议依据 / Protocol: blob-transfer.md §5 + design §4.2 (Computer on_tool_call mint).
        """
        content = raw.get("content")
        if not isinstance(content, list):
            return
        budget = self.computer.blob_thresholds.inline_budget
        too_large_cap = self.computer.blob_thresholds.too_large_cap
        for item in content:
            if not isinstance(item, dict):
                continue
            # 提取候选字节字段 / Extract candidate bytes field
            payload_b64: str | None = None
            mime: str = str(item.get("mimeType") or "")
            inline_key: str | None = None
            # ImageContent / AudioContent：顶层 ``data`` (base64) + ``mimeType``
            if isinstance(item.get("data"), str):
                payload_b64 = item["data"]
                inline_key = "data"
            # EmbeddedResource.BlobResourceContents：``resource.blob`` (base64) + ``resource.mimeType``
            elif isinstance(item.get("resource"), dict) and isinstance(item["resource"].get("blob"), str):
                payload_b64 = item["resource"]["blob"]
                inline_key = "resource.blob"
                mime = str(item["resource"].get("mimeType") or mime)
            if payload_b64 is None:
                continue
            try:
                payload_bytes = base64.b64decode(payload_b64, validate=False)
            except Exception:  # noqa: BLE001 — 非合法 base64 视为不铸造（直接保留原样）
                continue
            size = len(payload_bytes)
            if size <= budget:
                # 小尺寸：原样内联 / Below budget: keep inline
                continue
            if size > too_large_cap:
                # 超绝对上限：Computer 端拒绝铸造，记 warning；上游 MCP 工具结果转 isError
                # Over hard cap: refuse to mint; convert to error (DoS defense)
                logger.warning(f"on_tool_call binary item size {size} exceeds too_large_cap {too_large_cap}; skipping mint")
                continue
            # _meta 形状校验前置到 mint 之前，避免上游 MCP 工具 dump 出非 dict ``_meta``（如 None）
            # 导致 ``.blobspool`` 落盘后无引用孤儿 cid（依赖后续 GC 清理）.
            # Validate / prepare ``_meta`` BEFORE minting so non-dict ``_meta`` (e.g. ``None`` from
            # some pydantic dumps) cannot leave an orphan cid in ``.blobspool``.
            # ``dict.setdefault`` 对 ``None`` 不替换（返回原 ``None``），故必须显式处理三态：
            # ``dict.setdefault`` does NOT replace ``None`` values, so handle three states explicitly:
            existing_meta = item.get("_meta")
            if existing_meta is None:
                meta: dict[str, Any] = {}
                item["_meta"] = meta
            elif isinstance(existing_meta, dict):
                meta = existing_meta
            else:
                logger.warning(
                    f"on_tool_call skipping mint: item['_meta'] is not a dict ({type(existing_meta).__name__}); keeping inline",
                )
                continue
            try:
                handle = self.computer.mint_toolspool_handle(payload_bytes, mime or "application/octet-stream")
            except Exception as e:  # noqa: BLE001 — 铸造失败不阻断整轮 tool_call，保留原始内联字节
                logger.warning(f"on_tool_call mint failed for item size={size}: {e}; keeping inline")
                continue
            # 写 _meta.a2c_blob_handle + 清空内联字节 / Write sideband, clear inline payload
            meta["a2c_blob_handle"] = handle
            meta["a2c_total_size"] = size
            meta["a2c_sha256"] = hashlib.sha256(payload_bytes).hexdigest()
            # 清空内联载体 / Clear inline carrier
            if inline_key == "data":
                item["data"] = ""
            elif inline_key == "resource.blob":
                item["resource"]["blob"] = ""

    async def on_get_tools(self, data: GetToolsReq) -> GetToolsRet:
        """
        信令服务器通知计算机端，有工具调用请求

        Args:
            data (GetToolsReq): 请求数据
        """
        # Server 通过 session 保证请求来自同一 office，无需在此验证 agent 与 office_id 的关系
        # Server guarantees request is from same office via session, no need to validate agent vs office_id here
        if self.computer.name != data["computer"]:
            raise SMCPNamespaceError("计算机标识不匹配")

        mcp_tools = await self.computer.aget_available_tools()

        return GetToolsRet(tools=mcp_tools, req_id=data["req_id"])

    async def on_get_desktop(self, data: GetDeskTopReq) -> GetDeskTopRet:
        """
        获取当前计算机桌面（窗口资源组织后的视图）。
        Get current desktop organized from window resources.

        Args:
            data (GetDeskTopReq): 请求数据（包含 computer, robot_id, req_id 等）。

        Returns:
            GetDeskTopRet: 桌面数据与 req_id。
        """
        # Server 通过 session 保证请求来自同一 office，无需在此验证 agent 与 office_id 的关系
        # Server guarantees request is from same office via session, no need to validate agent vs office_id here
        if self.computer.name != data["computer"]:
            raise SMCPNamespaceError("计算机标识不匹配")
        size = data.get("desktop_size")
        window_uri = data.get("window")
        desktops = await self.computer.get_desktop(size=size, window_uri=window_uri)
        return GetDeskTopRet(desktops=desktops, req_id=data["req_id"])

    async def on_get_config(self, data: GetComputerConfigReq) -> GetComputerConfigRet:
        """
        获取当前计算机的 MCP 配置（供 Agent 端刷新使用）。
        Get current machine MCP configuration for Agent refresh.

        中文：校验计算机标识后，收集并序列化所有 MCP Server 配置，返回 SMCP 协议定义的配置结构。
        English: Validate computer identifier, then collect and serialize all MCP server configs
        into SMCP protocol defined structure.

        Args:
            data (GetComputerConfigReq): 请求数据。Request payload.

        Returns:
            GetComputerConfigRet: SMCP 协议定义的 MCP 配置返回。SMCP formatted MCP configuration.
        """
        # Server 通过 session 保证请求来自同一 office，无需在此验证 agent 与 office_id 的关系
        # Server guarantees request is from same office via session, no need to validate agent vs office_id here
        if self.computer.name != data["computer"]:
            raise SMCPNamespaceError("计算机标识不匹配")

        servers: dict[str, dict] = {}
        # #149：数据源 = **运行期活跃集的 raw 投影**（F2/PROTO-2：wire 投影 MUST 读运行期权威、MUST NOT 读构造期死快照）。
        # active_server_configs() 的 SET 取 manager 运行期权威、body 取未渲染 raw（占位符字面保留、绝不外泄已解析 secret）。
        # #149: source = raw projection of the runtime-active set (F2/PROTO-2: wire MUST read runtime authority, never the
        # construction-time dead snapshot). SET from manager authority; body kept raw (placeholders literal, no secret leak).
        for cfg in self.computer.active_server_configs():
            # 身份键 = bundle_id（协议 #18）；从 raw config derive（与注册边界 seam 一致，raw #17）。
            # no-double-open：同 bundle_id 保留首个（与 manager boot first-wins 一致）。
            bundle_id = resolve_bundle_id(cfg)
            if bundle_id in servers:
                continue
            # 使用强校验转换为协议定义（中英文）/ Validate strictly to protocol definition (bilingual)
            # 若类型不匹配，抛出异常，属于硬性 Bug / If mismatched, raise to surface a hard bug.
            validated_server: dict = TypeAdapter(SMCPServerConfigDict).validate_python(cfg.model_dump(mode="json"), from_attributes=True)
            # 物化解析后 bundle_id（entry 携 bundle_id + name(display)，供 Agent tool→server 归属桥）
            validated_server["bundle_id"] = bundle_id
            servers[bundle_id] = validated_server

        inputs: list[MCPServerInput] = []
        for i in self.computer.inputs:
            validated_input: MCPServerInput = TypeAdapter(MCPServerInput).validate_python(i.model_dump(mode="json"), from_attributes=True)
            inputs.append(validated_input)

        # 端到端返回强校验（中英双语）/ End-to-end response strict validation (bilingual)
        ret = TypeAdapter(GetComputerConfigRet).validate_python({"servers": servers, "inputs": inputs})
        return ret

    async def on_get_resources(self, data: GetResourcesReq) -> GetResourcesRet | ErrorPayload:
        """
        透明转发指定 MCP Server 的 ``resources/list``（含 cursor 翻页）。
        Transparent forward of a MCP Server's ``resources/list`` (with cursor pagination).

        协议依据 / Protocol: a2c-smcp-protocol events.md#client:get_resources。
        Computer 不做 scheme / 元数据过滤、不做跨 Server 聚合；翻页由 Agent 通过 cursor 控制。
        Computer does no scheme/metadata filtering and no cross-server aggregation; pagination is Agent-driven.

        错误语义（flat ErrorPayload，经 Socket.IO ack 第一参回传，无嵌套 envelope）/
        Error semantics (flat ErrorPayload returned as the Socket.IO ack first arg, no nested envelope):
          - ``mcp_server`` 未注册 → ``4014 MCP Server Not Found``
          - 目标 Server 未声明 ``resources`` 能力 → ``4015 MCP Capability Not Supported``

        Args:
            data (GetResourcesReq): 请求数据（computer / mcp_server / 可选 cursor / req_id）。

        Returns:
            GetResourcesRet | ErrorPayload: 成功为资源页，失败为 flat ErrorPayload。
        """
        # Server 通过 session 保证请求来自同一 office，无需在此验证 agent 与 office_id 的关系
        # Server guarantees request is from same office via session, no need to validate agent vs office_id here
        if self.computer.name != data["computer"]:
            raise SMCPNamespaceError("计算机标识不匹配")
        mcp_server = data["mcp_server"]
        cursor = data.get("cursor")
        try:
            resources, next_cursor = await self.computer.get_resources(mcp_server, cursor)
        except MCPServerNotFoundError as e:
            logger.warning(f"client:get_resources 引用未注册 MCP Server '{mcp_server}' / unregistered server: {e}")
            return ErrorPayload(
                code=int(ErrorCode.MCP_SERVER_NOT_FOUND),
                message="MCP Server not registered",
                mcp_server=mcp_server,
            )
        except MCPCapabilityNotSupportedError as e:
            logger.warning(f"client:get_resources MCP Server '{mcp_server}' 未声明 resources 能力 / capability missing: {e}")
            return ErrorPayload(
                code=int(ErrorCode.MCP_CAPABILITY_NOT_SUPPORTED),
                message="MCP Server does not support 'resources' capability",
                mcp_server=mcp_server,
                capability="resources",
            )
        ret: GetResourcesRet = {
            "resources": [_to_a2c_resource(r) for r in resources],
            "req_id": data["req_id"],
        }
        if next_cursor is not None:
            ret["next_cursor"] = next_cursor
        return ret

    async def on_get_blob(self, data: GetBlobReq) -> GetBlobRet | ErrorPayload:
        """
        通用二进制拉取 / Generic binary pull.

        协议依据 / Protocol: a2c-smcp-protocol events.md#client:get_blob + blob-transfer.md。
        无状态、幂等、可并行不同 ``chunk_offset``——Computer 不保留任何 session / cursor。
        Stateless, idempotent, parallel-safe across ``chunk_offset``s — Computer keeps no
        session / cursor state.

        安全 / Security (blob-transfer.md §5.4):
          - 句柄解码 + kind 派发 → resolver 重施铸造通道边界校验，**绝不**信任句柄内容
          - 单块大小 clamp 到 ``BlobThresholds.chunk_max_bytes``，保证 base64+envelope ≤ Server buffer

        错误语义（flat ErrorPayload，无嵌套 envelope）/ Errors (flat ErrorPayload):
          - 4018 ``invalid_handle``：句柄格式非法 / 不识别 / kind 未注册 resolver
          - 4018 ``forbidden``：resolver 重施鉴权失败（如 skill orphan / 沙箱拒绝）
          - 4018 ``gone``：源已不可达（cid 已 GC / SKILL 卸载）
          - 4018 ``range``：``chunk_offset`` < 0 或 > ``total_size``

        Args:
            data (GetBlobReq): ``computer`` / ``blob_handle`` / 可选 ``chunk_offset`` / 可选 ``max_chunk_bytes`` / ``req_id``。

        Returns:
            GetBlobRet | ErrorPayload: 成功为切片块（``base64`` 编码），失败为 flat ErrorPayload。
        """
        # 核心逻辑抽取至模块级 ``_process_get_blob``，让同步 wire 测试 mock 与本 async wrapper
        # 复用同一份实现，避免"两份同源 handler 逻辑双份维护"的脆弱点（PR #52 fix-review）.
        # Core logic extracted to module-level ``_process_get_blob``, shared with sync wire mock,
        # eliminating dual-maintenance of equivalent sync/async handler bodies (PR #52 fix-review).
        #
        # 🟡5（隔离审查）：``kind=path`` 每块都要 settings 解析 + realpath / lstat / open，全是同步
        # I/O，放事件循环上会与心跳/其它 ack 抢时间片 → 仅该分支 offload 到 worker 线程。
        # 其余 kind 保持原有在循环内执行（其 resolver 的并发语义未变，避免顺带改变 skill/toolspool
        # 的行为）。解码是纯计算，额外一次只为分流，成本可忽略。
        # Only the path branch is offloaded: it does per-chunk settings parsing + realpath/lstat/open.
        # Other kinds keep their existing in-loop execution so their resolver semantics are unchanged.
        try:
            kind, _payload = decode_blob_handle(data["blob_handle"])
        except BlobHandleInvalidError:
            # 交给同步核心统一产出 4018 invalid_handle（保持错误路径单一实现）
            return _process_get_blob(data, self.computer)
        if kind == HANDLE_KIND_PATH:
            return await asyncio.to_thread(_process_get_blob, data, self.computer)
        return _process_get_blob(data, self.computer)

    async def on_resolve_path(self, data: ResolvePathReq) -> ResolvePathRet | ErrorPayload:
        """
        按路径读取 / Read by path（``client:resolve_path``，v0.5.0 #236 / protocol#65）.

        协议依据 / Protocol: a2c-smcp-protocol events.md §client:resolve_path；
        blob-transfer.md §生产者三：按路径读取；security.md §读取通道安全。

        语义 / Semantics：Agent 给出 Computer 本地路径 → ``normalize_path`` → ``readRoots`` 围栏 →
        非严格 realpath 围栏 → 固定拒绝集 → 类型预检 → 非阻塞打开 → 同一句柄 stat/sha256 →
        **现铸** ``blob_handle``。字节仍由 ``client:get_blob`` 拉取（本事件不传字节）。
        授权边界 = settings ``readRoots``（**默认空 = 不可读**）；越界判定先于存在性探测，
        ``readRoots`` 之外的路径一律 ``forbidden``、不泄露存在性。

        错误语义（flat ErrorPayload，经 Socket.IO ack 第一参回传，无嵌套 envelope）/
        Errors (flat ErrorPayload, no nested envelope): ``4020`` ``details.reason`` ∈
        ``invalid_path`` / ``forbidden`` / ``not_found`` / ``not_a_file``（开放枚举）。

        Args:
            data (ResolvePathReq): ``computer`` / ``path`` / ``req_id``。

        Returns:
            ResolvePathRet | ErrorPayload: 成功为规范路径 + 元数据 + 现铸句柄，失败为 flat 4020。
        """
        # 与 on_get_blob 同款抽取：模块级纯同步核心（_process_resolve_path），同步 wire 测试复用。
        # Same extraction as on_get_blob: module-level sync core shared with sync wire tests.
        #
        # ⚠️ **MUST 离开事件循环**（隔离审查裁决）：path core 在铸造期对**全量文件**算 sha256
        # （协议无大小上限），数 GB 文件上是秒级同步 I/O。直接在 async handler 里跑会阻塞
        # socket.io 事件循环——心跳发不出（连接被判死）、同连接上的 ``client:tool_call`` 等 ack
        # 全部排队超时。故 offload 到 worker 线程；``get_blob`` 的 path 分支只做 stat/单块 slice
        # （有界、受 ``chunk_max_bytes`` 约束）故仍同步执行。
        # MUST leave the event loop: mint-time sha256 is computed over the *whole* file (the
        # protocol sets no size cap). Running it inline would stall the socket.io loop — missed
        # heartbeats and timed-out tool calls on the same connection. Pull-path work is bounded
        # by chunk_max_bytes, so it stays synchronous.
        return await asyncio.to_thread(_process_resolve_path, data, self.computer)

    async def on_put_blob(self, data: PutBlobReq) -> PutBlobRet | ErrorPayload:
        """
        上行写入单块处理 / Upload-write chunk handling（``client:put_blob``，v0.4.0 #196）.

        协议依据 / Protocol: a2c-smcp-protocol events.md §client:put_blob + blob-transfer.md §3/§7。
        与 ``client:get_blob`` 的**方向镜像**：``chunk_offset`` / ``eof`` 由 Agent 驱动推进，
        ``sha256`` / ``total_size`` 由 Agent 声明、Computer 校验。核心逻辑（声明校验 / in-order /
        ``.part`` + 增量 sha256 / 原子 rename / 有界会话）全部在
        :class:`a2c_smcp.computer.blob.upload.BlobUploadStore`。

        安全 / Security (blob-transfer.md §7):
          - 写入沙箱由写入原语强制：落盘目标 = settings ``landingRoot``（config-first，仅受信 scope
            可设，project 供给已被 ``TRUSTED_SCOPE_ONLY_FIELDS`` 过滤）；``landing_path`` 构造上
            严格落于 root 内，Agent 拿不到写任意路径的能力
          - fail-closed：landing root 未配置 / 不可写 → ``4019 forbidden``（零字节落盘）

        错误语义（flat ErrorPayload，无嵌套 envelope）/ Errors (flat ErrorPayload, §4019 开放枚举):
          - ``invalid_declaration``：首块声明非法（``total_size < 1`` / 字段缺失 / sha256 非 64-hex /
            后续块重复携带声明字段 / blob 非 base64）
          - ``too_large``：声明超 ``upload_max_bytes``（首块决断，零字节落盘）
          - ``busy``：并发在途会话达上限（Agent SHOULD 退避后从 0 重传）
          - ``invalid_upload``：``upload_id`` 未知 / 闲置超时作废
          - ``range``：``chunk_offset != 已收字节``；末块总量不闭合
          - ``integrity``：末块重算 sha256 与声明不符（丢弃 ``.part``，不返回 path）
          - ``forbidden`` / ``io_error``：沙箱不可写 / 落盘 IO 失败

        Args:
            data (PutBlobReq): ``computer`` / 可选 ``upload_id``（缺省首块）/ ``chunk_offset`` /
                ``eof`` / 首块声明（``total_size`` / ``sha256`` / 可选 ``name_hint``）/ ``blob`` / ``req_id``。

        Returns:
            PutBlobRet | ErrorPayload: 成功为块 ack（末块含 ``landing_path``），失败为 flat 4019。
        """
        # 与 on_get_blob 同款抽取：模块级纯函数核心（_process_put_blob），同步 wire 测试复用。
        # Same extraction as on_get_blob: module-level pure core shared with sync wire tests.
        return _process_put_blob(data, self.computer)

    async def on_get_skills(self, data: GetSkillsReq) -> GetSkillsRet:
        """
        SKILL 清单发现 / SKILL inventory discovery（``client:get_skills``）.

        协议依据 / Protocol: events.md#client:get_skills；skill.md §6（排除孤儿 / 不排序 / 不去重 / 不读 body）。
        从 Registry 取**活跃** SKILL 轻量元数据（``A2CSkillRef`` 列表，不含 SKILL.md body——body 由
        ``client:get_skill`` 拉取）；孤儿（source 消失）由 :meth:`Computer.get_skills` 经 ``active_refs`` 排除。
        Returns lightweight active SKILL refs (orphans excluded; no body). Body is fetched via get_skill.

        Args:
            data (GetSkillsReq): 请求数据（computer / req_id）。

        Returns:
            GetSkillsRet: ``skills`` 列表 + ``req_id``。
        """
        # Server 通过 session 保证请求来自同一 office；computer 标识仍需匹配（隔离不变量显式 raise）
        if self.computer.name != data["computer"]:
            raise SMCPNamespaceError("计算机标识不匹配")
        # #317：首装触发之一「首次 client:get_skills」——对尚未覆盖的可用 mcp 源做**有界**惰性发现。
        # 先校验 computer 再触发（畸形请求不得占用全量 RPC）；方法自身吞超时/异常，wire 不因此硬错。
        try:
            await self.computer.aensure_skills_discovered()
        except Exception as e:  # pragma: no cover — 防御性兜底（方法内部已各自降级）
            logger.error("client:get_skills 惰性发现失败（返回当前 registry）: %s", e, exc_info=True)
        return GetSkillsRet(skills=self.computer.get_skills(), req_id=data["req_id"])

    async def on_get_skill(self, data: GetSkillReq) -> GetSkillRet | ErrorPayload:
        """
        SKILL 包内单资源渐进式披露 / Progressive disclosure of one in-package SKILL resource（``client:get_skill``）.

        协议依据 / Protocol: events.md#client:get_skill；skill.md §9（安全模型）；blob-transfer.md §5（生产者通道）。

        错误语义（flat ErrorPayload，经 Socket.IO ack 第一参回传，无嵌套 envelope）/ Errors:
          - ``4016`` ``SKILL_NAME_INVALID``（``details.name``）：``name`` 违反 SKILL name lexer；
          - ``4014``（复用 ``MCP_SERVER_NOT_FOUND``，``details.name``）：``name`` 合法但 Registry 未命中 / 孤儿；
          - ``4017`` ``SKILL_RESOURCE_NOT_ACCESSIBLE``（``details.reason`` / ``rel_path`` / ``total_size``）：
            ``rel_path`` 沙箱穿越 / ``.skillenv`` forbidden / not_found / too_large（too_large **不铸句柄**）。

        成功路径 / Success path：
          - 仅 **SKILL.md** 剥 frontmatter（消费字节 = 剥离后 body）；其它资源 = 原始字节；
          - 文本且 ``total_size`` ≤ 内联预算 → ``body`` 内联；否则铸 ``blob_handle`` 转 ``client:get_blob``；
          - ``body`` 与 ``blob_handle`` **恰一存在**（经 :class:`GetSkillRetModel` XOR 服务侧自校验）。

        Args:
            data (GetSkillReq): 请求数据（computer / name / 可选 rel_path / req_id）。

        Returns:
            GetSkillRet | ErrorPayload: 成功为单资源响应，失败为 flat ErrorPayload。
        """
        if self.computer.name != data["computer"]:
            raise SMCPNamespaceError("计算机标识不匹配")
        name = data["name"]
        rel_path = data.get("rel_path")

        # 1) name lexer → 4016（格式硬错）/ malformed name → 4016
        try:
            parse_skill_name(name)
        except SkillNameError as e:
            logger.warning(f"client:get_skill invalid skill name {name!r}: {e.reason}")
            return _skill_name_invalid(name)

        # 2) Registry 解析 → 4014（合法但未注册 / 孤儿）/ valid-but-absent → 4014
        ref = self.computer.get_skill_ref(name)
        if ref is None:
            logger.warning(f"client:get_skill name not in registry (unregistered or orphaned): {name!r}")
            return _skill_not_found(name)

        # 3) 沙箱解析 + 消费字节视图 → 4017（traversal/forbidden/not_found/too_large）
        try:
            view = self.computer.read_skill_resource(ref, rel_path)
        except SkillSandboxError as e:
            logger.warning(f"client:get_skill resource not accessible: name={name!r} reason={e.reason} rel={e.rel_path!r}")
            return _skill_resource_error(e)

        # 4) inline body vs blob_handle（文本且 ≤ 内联预算 → body；否则铸句柄）
        budget = self.computer.blob_thresholds.inline_budget
        body: str | None = None
        if view.is_text and view.total_size <= budget:
            try:
                body = view.read_all().decode("utf-8")
            except UnicodeDecodeError:
                # 声称文本但非 UTF-8 → 回退句柄路径（保守，避免内联破损字符串）
                logger.debug(f"client:get_skill {name!r} rel={view.rel_path!r} textual mime but not UTF-8; routing to blob_handle")
                body = None
        blob_handle: str | None = None
        if body is None:
            # too_large 已在 read_skill_resource 铸造期拦截（抛 4017），此处铸句柄安全
            blob_handle = encode_skill_handle(name, view.rel_path)

        # 5) 服务侧 XOR 自校验 + 规整 wire 形态（exclude_none 丢弃缺席的 body/blob_handle）
        model = GetSkillRetModel(
            name=name,
            rel_path=view.rel_path,
            mime_type=view.mime,
            total_size=view.total_size,
            sha256=view.sha256,
            req_id=data["req_id"],
            body=body,
            blob_handle=blob_handle,
        )
        return cast(GetSkillRet, model.model_dump(exclude_none=True))


def _skill_name_invalid(name: str) -> ErrorPayload:
    """``4016 SKILL_NAME_INVALID`` flat ErrorPayload（``details.name``，error-handling.md §4016）。"""
    return ErrorPayload(code=int(ErrorCode.SKILL_NAME_INVALID), message="Invalid skill name", details={"name": name})


def _skill_not_found(name: str) -> ErrorPayload:
    """``4014`` 复用 flat ErrorPayload：name 合法但 Registry 未命中（未注册 / 卸载 / 孤儿）。

    SKILL 通道复用 ``MCP_SERVER_NOT_FOUND`` 语义（error-handling.md §SKILL）；``name`` 经 ``details`` 下沉
    （SKILL 按 name 寻址、非 mcp_server(bundle_id)，故不平铺 ``mcp_server``）。
    """
    return ErrorPayload(code=int(ErrorCode.MCP_SERVER_NOT_FOUND), message="Skill not found", details={"name": name})


def _skill_resource_error(e: SkillSandboxError) -> ErrorPayload:
    """``4017 SKILL_RESOURCE_NOT_ACCESSIBLE`` flat ErrorPayload（``details.reason`` / ``rel_path`` / ``total_size``）。

    ``reason`` 为开放枚举（traversal/forbidden/not_found/too_large）；``total_size`` 仅 too_large 携带
    （error-handling.md §4017）。``.skillenv`` 等敏感文件存在/不存在**同 reason** forbidden（不泄漏存在性）。
    """
    details: dict[str, Any] = {"reason": e.reason, "rel_path": e.rel_path}
    if e.total_size is not None:
        details["total_size"] = e.total_size
    return ErrorPayload(code=int(ErrorCode.SKILL_RESOURCE_NOT_ACCESSIBLE), message="Skill resource not accessible", details=details)


def _blob_error(*, reason: str) -> ErrorPayload:
    """构造 ``4018 Blob Not Accessible`` flat ErrorPayload，``reason`` 经 ``details`` 下沉。
    Build ``4018`` flat ErrorPayload with ``reason`` under ``details`` (per error-handling.md §4018).
    """
    return ErrorPayload(
        code=int(ErrorCode.BLOB_NOT_ACCESSIBLE),
        message="Blob not accessible",
        details={"reason": reason},
    )


def _path_error(*, reason: str) -> ErrorPayload:
    """构造 ``4020 Path Not Accessible`` flat ErrorPayload，``reason`` 经 ``details`` 下沉。
    Build ``4020`` flat ErrorPayload with ``reason`` under ``details`` (error-handling.md §4020).
    """
    return ErrorPayload(
        code=int(ErrorCode.PATH_NOT_ACCESSIBLE),
        message="Path not accessible",
        details={"reason": reason},
    )


def _process_resolve_path(data: ResolvePathReq, computer: Computer) -> ResolvePathRet | ErrorPayload:
    """``client:resolve_path`` 的纯同步核心逻辑（v0.5.0 #236 / protocol#65）。

    Pure synchronous core for ``client:resolve_path``.

    抽取模式与 :func:`_process_get_blob` 一致：同步 ``socketio.Client`` wire 测试 mock 与 async
    :meth:`SMCPComputerClient.on_resolve_path` 复用同一份实现。完整协议 / 安全 / 错误语义文档保留在
    async wrapper 上。

    Args:
        data: ``ResolvePathReq`` payload（``computer`` / ``path`` / ``req_id``）。
        computer: 持有 ``name`` / ``path_access_policy`` / ``resolve_read_path`` 的 ``Computer`` 实例。

    Returns:
        ``ResolvePathRet``（成功）或 ``ErrorPayload``（``4020`` 四 reason / ``500``）。

    Raises:
        SMCPNamespaceError: ``computer.name`` 与 ``data["computer"]`` 不匹配（防御纵深，理论不可达）。
    """
    if computer.name != data["computer"]:
        raise SMCPNamespaceError("计算机标识不匹配")

    # 在 try 之前取局部变量：``except`` 内的日志不得再索引 payload——缺失字段的二次 KeyError
    # 会顶替原异常逃出 handler，连 500 ack 都发不出（🟡3）。
    # Capture the path before the try: indexing it inside `except` could raise a second KeyError
    # and replace the original exception, leaving the caller without any ack.
    path = data.get("path")

    # 一次解析得出本请求的授权快照（读根 + 拒绝集）；守卫与管线共用同一份视图。
    # One settings parse per request; the guard and the pipeline share the snapshot.
    #
    # 未预期异常兜底：``path_access_policy`` / ``resolve_read_path`` 可能抛 OSError（如 skill home
    # 创建失败、settings 目录不可读）。异常逃出 handler ⇒ **不发 ack** ⇒ Agent 挂到自身超时；
    # 「凡有 ack 通道 ⇒ 失败必须产出 ack」是硬约束，故映射为 flat 500（文案笼统、原文只进日志）。
    # Any unexpected exception must still produce an ack: map it to the generic flat 500.
    # ``SMCPNamespaceError``（隔离不变量）在 try 之外抛出，绝不被吞。
    try:
        policy = computer.path_access_policy()

        # fail-closed 显式守卫（**防御纵深**）：``readRoots`` 为空一律 forbidden，且**不触碰目标路径**
        # （不 lstat / 不 open；授权视图本身仍需读 settings 文件，这是判定的前提）。
        # 规范判据在 path core 第 2 步（``_run_pipeline``，流 1 已有单测）；此处再查一层是刻意的——
        # 授权缺省值必须在接线层也成立，不能只依赖下游实现，也不让任何下游回归静默打开读取面。
        # Defense in depth: the normative check is path core step 2 (covered by stream 1's tests);
        # repeating it here keeps fail-closed true at the wiring layer even if path core regresses.
        if not policy.roots:
            logger.warning("client:resolve_path 拒绝：readRoots 未配置（默认不可读）/ no readRoots configured")
            return _path_error(reason="forbidden")

        # 取值用 ``data["path"]``（``ResolvePathReq`` 为 total=True，Server 已校验）；缺失时
        # KeyError 落入下面的 ``except Exception`` → 仍有 500 ack（🟡3）。
        # Index here (total=True, Server-validated); a missing key lands in `except Exception` → 500 ack.
        resolved = computer.resolve_read_path(data["path"], policy=policy)
    except PathResolveError as exc:
        logger.warning(f"client:resolve_path 拒绝：reason={exc.reason} path={path!r}")
        return _path_error(reason=exc.reason)
    except Exception:
        logger.exception(f"client:resolve_path 未预期异常 path={path!r}")
        return build_internal_error()

    return ResolvePathRet(
        canonical_path=resolved.canonical_path,
        blob_handle=resolved.blob_handle,
        mime_type=resolved.mime_type,
        total_size=resolved.total_size,
        sha256=resolved.sha256,
        mtime=resolved.mtime,
        req_id=data["req_id"],
    )


def _clamp_chunk_or_none(computer: Computer, requested: Any) -> int | None:
    """clamp 客户建议的单块大小；**类型非法**（线上可达）返回 ``None`` 而非抛异常（🟡2）。

    Server 的 ``parse_payload`` 是 lax 校验（``"1024"`` 会被强制为 int 通过），但 relay 转发的是
    **原始 payload**——Computer 会收到字符串。``clamp_chunk`` 内 ``requested <= 0`` 对 str 抛
    ``TypeError``；若发生在受保护块之外会逃出 handler ⇒ 不发 ack ⇒ Agent 挂到自身超时。
    Return None for a malformed value so the handler can answer with a flat 400 instead.
    """
    try:
        return computer.blob_thresholds.clamp_chunk(requested)
    except (TypeError, ValueError):
        return None


def _build_chunk_ret(
    *,
    blob_handle: str,
    mime_type: str,
    total_size: int,
    sha256: str,
    chunk_offset: int,
    chunk: bytes,
    req_id: str,
) -> GetBlobRet:
    """组装单块 ``GetBlobRet`` —— 所有 kind 共用，线上形状的**单一真相源**（🟡6）。

    Build one chunk ``GetBlobRet``; the single source of truth for the wire shape across kinds.

    ``eof`` 用 ``len(chunk)`` 形式（``chunk_offset + len(chunk) == total_size``）：对 OS 短读
    健壮，与历史 ``_process_get_blob`` 语义一致。
    """
    ret: GetBlobRet = {
        "blob_handle": blob_handle,
        "mime_type": mime_type,
        "total_size": total_size,
        "sha256": sha256,
        "chunk_offset": chunk_offset,
        "eof": chunk_offset + len(chunk) == total_size,
        "blob": base64.b64encode(chunk).decode("ascii"),
        "req_id": req_id,
    }
    return ret


def _process_path_get_blob(data: GetBlobReq, computer: Computer, payload: Mapping[str, Any]) -> GetBlobRet | ErrorPayload:
    """``client:get_blob`` 的 ``kind=path`` 分支：拉取期复核 + 切片（v0.5.0 #236 / protocol#65）。

    Pull-time branch for ``kind=path`` handles: revalidate against the *current* ``readRoots``
    and filesystem state, then slice from the **same opened handle**.

    协议依据 / Protocol: blob-transfer.md §Computer 处理流程（拉取期复核）；§生产者三.
    错误映射（``4018`` 枚举不变）/ Error mapping (4018 enum unchanged)：
      - 越界 / 撤权 / 命中固定拒绝集 / 其余打开错误 → ``BlobHandleForbiddenError`` → ``forbidden``
      - 删除 / 非普通文件 / stat 键不符（已改写）→ ``BlobHandleGoneError`` → ``gone``
      - 句柄结构非法 → ``BlobHandleInvalidError`` → ``invalid_handle``
      - ``chunk_offset`` 越界 → ``range``

    ⚠️ ``PathPullResult`` 持有已打开句柄：本函数在 ``finally`` 中 ``close()``（幂等），
    覆盖 range 早退与正常返回两条路径——GC 兜底不足以应对高频拉取。

    Args:
        data: ``GetBlobReq`` payload.
        computer: 持有 ``pull_path_blob`` / ``blob_thresholds`` 的 ``Computer``.
        payload: ``decode_blob_handle`` 得到的 ``kind=path`` 载荷（**不**被信任）。

    Returns:
        ``GetBlobRet``（成功）或 ``ErrorPayload``（``4018``）。
    """
    chunk_offset = data.get("chunk_offset", 0)
    clamped = _clamp_chunk_or_none(computer, data.get("max_chunk_bytes"))
    if clamped is None:
        logger.warning(f"client:get_blob 非法 max_chunk_bytes={data.get('max_chunk_bytes')!r}（path 分支）")
        return build_bad_request_error()
    max_chunk_bytes = clamped

    # 复核在 try 之外：失败时尚未打开句柄（或已由 path core 内部释放），无需 close。
    # Revalidation happens before the try: on failure no handle is owned by us.
    #
    # 每请求**一次** settings 解析（🟡5）：快照同时供复核与拒绝集使用。
    # One settings parse per request (snapshot shared by revalidation and rejection set).
    try:
        policy = computer.path_access_policy()
        pull = computer.pull_path_blob(payload, policy=policy)
    except BlobHandleError as exc:
        reason = getattr(exc, "reason", "forbidden")
        logger.warning(f"client:get_blob path handle rejected: {reason}: {exc}")
        return _blob_error(reason=reason)
    except Exception:
        # 未预期异常必须仍产出 ack（否则 Agent 挂到自身超时）；文案笼统、原文只进日志。
        # Any unexpected error still produces an ack (flat 500); the traceback stays in logs.
        logger.exception("client:get_blob path 分支未预期异常 / unexpected error in path branch")
        return build_internal_error()

    try:
        if not isinstance(chunk_offset, int) or chunk_offset < 0 or chunk_offset > pull.total_size:
            logger.warning(
                f"client:get_blob range out of bounds (path): offset={chunk_offset}, total_size={pull.total_size}",
            )
            return _blob_error(reason="range")
        remaining = pull.total_size - chunk_offset
        slice_len = min(max_chunk_bytes, remaining)
        chunk = pull.slice(chunk_offset, slice_len)
        return _build_chunk_ret(
            blob_handle=data["blob_handle"],
            mime_type=pull.mime_type,
            total_size=pull.total_size,
            sha256=pull.sha256,
            chunk_offset=chunk_offset,
            chunk=chunk,
            req_id=data["req_id"],
        )
    except Exception:
        # 🟡2：``pull.slice`` 走真实文件读（NFS/FUSE 可抛 ESTALE / EIO）。异常穿过 ``finally``
        # 逃出 handler ⇒ 不发 ack ⇒ Agent 挂到超时；此处仍必须产出 ack。``finally`` 保持 close。
        # Slice does real file I/O (NFS/FUSE can raise ESTALE/EIO); still answer with a flat 500.
        logger.exception("client:get_blob path 切片未预期异常 / unexpected error while slicing")
        return build_internal_error()
    finally:
        pull.close()


def _process_get_blob(data: GetBlobReq, computer: Computer) -> GetBlobRet | ErrorPayload:
    """通用二进制拉取的纯同步核心逻辑 / Pure synchronous core logic for ``client:get_blob``.

    抽取自 :meth:`SMCPComputerClient.on_get_blob`（v0.2.1 #51 PR #52 fix-review）；让同步
    ``socketio.Client`` wire 测试 mock 与 async ``SMCPComputerClient`` 复用同一份实现，
    消除"两份同源 handler 逻辑双份维护"的脆弱点。``on_get_blob`` body 本是同步代码
    （无 ``await``），抽取为纯函数零行为变更。
    Extracted from :meth:`SMCPComputerClient.on_get_blob` so sync ``socketio.Client`` (test
    wire mock) and async ``SMCPComputerClient`` share one implementation. The async handler's
    body is pure-sync code (no ``await``); extraction is behavior-neutral.

    完整协议依据 / 安全 / 错误语义文档保留在 :meth:`SMCPComputerClient.on_get_blob`.
    Full protocol / security / error semantics docs are retained on the async wrapper.

    Args:
        data: ``GetBlobReq`` payload.
        computer: 持有 ``name`` / ``blob_thresholds`` / ``blob_resolvers`` 的 ``Computer`` 实例.

    Returns:
        ``GetBlobRet`` (成功) 或 ``ErrorPayload`` (4018 invalid_handle / forbidden / gone / range).

    Raises:
        SMCPNamespaceError: ``computer.name`` 与 ``data["computer"]`` 不匹配（防御纵深，理论不可达）.
    """
    # office/role 隔离：Server 已保证同房间路由，但 ``computer`` 标识仍需匹配
    # office/role isolation: Server guarantees same-room routing, but ``computer`` MUST match
    if computer.name != data["computer"]:
        raise SMCPNamespaceError("计算机标识不匹配")

    handle = data["blob_handle"]
    chunk_offset = data.get("chunk_offset", 0)
    max_chunk_bytes_req = data.get("max_chunk_bytes")
    clamped = _clamp_chunk_or_none(computer, max_chunk_bytes_req)
    if clamped is None:
        logger.warning(f"client:get_blob 非法 max_chunk_bytes={max_chunk_bytes_req!r}")
        return build_bad_request_error()
    max_chunk_bytes = clamped

    # 1) 解码句柄 → kind 派发 / Decode handle → kind dispatch
    try:
        kind, payload = decode_blob_handle(handle)
    except BlobHandleInvalidError as e:
        logger.warning(f"client:get_blob invalid handle: {e}")
        return _blob_error(reason="invalid_handle")

    # v0.5.0 #236 / protocol#65：``kind=path`` 走拉取期复核特判——**不进**通用 resolver 表。
    # 理由：``ResolvedBlob`` 无 close 语义，range 失败等早退路径会漏掉已打开句柄（fd 泄漏）；
    # path 分支需要 try/finally 显式 close（``PathPullResult`` 自持打开句柄）。
    # kind=path is special-cased (not in the resolver table): the pull result owns an open
    # handle, so it MUST be closed in a finally block.
    if kind == HANDLE_KIND_PATH:
        return _process_path_get_blob(data, computer, payload)

    resolver = computer.blob_resolvers.get(kind)
    if resolver is None:
        logger.warning(f"client:get_blob no resolver for kind={kind!r}")
        return _blob_error(reason="invalid_handle")

    # 2) 解析（resolver 内部重施铸造通道边界校验）/ Resolve (resolver re-applies channel auth)
    try:
        resolved = resolver.resolve(payload)
    except BlobHandleError as e:
        reason = getattr(e, "reason", "forbidden")
        logger.warning(f"client:get_blob resolver rejected handle: kind={kind}, reason={reason}, err={e}")
        return _blob_error(reason=reason)

    # 3) 范围校验 / Range check
    if not isinstance(chunk_offset, int) or chunk_offset < 0 or chunk_offset > resolved.total_size:
        logger.warning(
            f"client:get_blob range out of bounds: offset={chunk_offset}, total_size={resolved.total_size}",
        )
        return _blob_error(reason="range")

    # 4) 切片 + base64 编码（单块 ≤ clamp 后的 max_chunk_bytes）/ Slice + base64 (chunk ≤ clamp)
    # v0.2.1 #51: 走 lazy slice，仅单 chunk 入内存（不再触发全量 read_bytes）
    # Lazy slice (v0.2.1 #51): only one chunk in memory; no full-file read triggered.
    remaining = resolved.total_size - chunk_offset
    slice_len = min(max_chunk_bytes, remaining)
    chunk = resolved.slice(chunk_offset, slice_len)
    # 与 path 分支共用 ``_build_chunk_ret``（线上形状单一真相源，🟡6）.
    return _build_chunk_ret(
        blob_handle=handle,
        mime_type=resolved.mime,
        total_size=resolved.total_size,
        sha256=resolved.sha256,
        chunk_offset=chunk_offset,
        chunk=chunk,
        req_id=data["req_id"],
    )


def _process_put_blob(data: PutBlobReq, computer: Computer) -> PutBlobRet | ErrorPayload:
    """上行写入单块的纯同步核心逻辑 / Pure synchronous core for one ``client:put_blob`` chunk.

    与 :func:`_process_get_blob` 同款抽取（v0.4.0 #196）：同步 ``socketio.Client`` wire 测试 mock
    与 async :meth:`SMCPComputerClient.on_put_blob` 复用同一份实现。会话/落盘细节全部委托
    :class:`a2c_smcp.computer.blob.upload.BlobUploadStore`（有界会话 MUST / landing 沙箱 / 4019 映射）。
    Same extraction pattern as ``_process_get_blob``; session & disk details live in BlobUploadStore.

    Args:
        data: ``PutBlobReq`` payload.
        computer: 持有 ``name`` / ``blob_upload_store`` 的 ``Computer`` 实例.

    Returns:
        ``PutBlobRet`` (成功；末块含 ``landing_path``) 或 ``ErrorPayload`` (4019).

    Raises:
        SMCPNamespaceError: ``computer.name`` 与 ``data["computer"]`` 不匹配（防御纵深，理论不可达）.
    """
    # office/role 隔离：Server 已保证同房间路由，但 ``computer`` 标识仍需匹配
    # office/role isolation: Server guarantees same-room routing, but ``computer`` MUST match
    if computer.name != data["computer"]:
        raise SMCPNamespaceError("计算机标识不匹配")
    return computer.blob_upload_store.handle_chunk(data)
