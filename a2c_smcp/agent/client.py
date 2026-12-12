"""
* 文件名: client
* 作者: JQQ
* 创建日期: 2025/9/30
* 最后修改日期: 2025/9/30
* 版权: 2023 JQQ. All rights reserved.
* 依赖: socketio, mcp, asyncio
* 描述: 异步Agent客户端实现 / Asynchronous Agent client implementation
"""

import asyncio
import time
import warnings
from collections.abc import Mapping
from typing import Any, cast

from mcp.types import CallToolResult, TextContent
from socketio import AsyncClient

from a2c_smcp import PROTOCOL_VERSION
from a2c_smcp.agent import _blob_sideband as _sb
from a2c_smcp.agent._cancel import CancelSendGate
from a2c_smcp.agent.auth import AgentAuthProvider
from a2c_smcp.agent.base import TOOL_CALL_TIMEOUT_ERRORS, BaseAgentClient, _the_computer_in_office
from a2c_smcp.agent.errors import SMCPProtocolError, raise_for_error_payload
from a2c_smcp.agent.types import AsyncAgentEventHandler, CancelSignal
from a2c_smcp.smcp import (
    ENTER_OFFICE_NOTIFICATION,
    GET_BLOB_EVENT,
    GET_CONFIG_EVENT,
    GET_DESKTOP_EVENT,
    GET_RESOURCES_EVENT,
    GET_SKILL_EVENT,
    GET_SKILLS_EVENT,
    GET_TOOLS_EVENT,
    JOIN_OFFICE_EVENT,
    LEAVE_OFFICE_NOTIFICATION,
    LIST_ROOM_EVENT,
    PUT_BLOB_EVENT,
    RESOLVE_PATH_EVENT,
    SMCP_NAMESPACE,
    TOOL_CALL_EVENT,
    UPDATE_CONFIG_NOTIFICATION,
    UPDATE_DESKTOP_NOTIFICATION,
    UPDATE_SKILLS_NOTIFICATION,
    UPDATE_TOOL_LIST_NOTIFICATION,
    EnterOfficeNotification,
    EnterOfficeReq,
    GetBlobRet,
    GetComputerConfigRet,
    GetDeskTopRet,
    GetResourcesRet,
    GetSkillRet,
    GetSkillsRet,
    GetToolsRet,
    LeaveOfficeNotification,
    ListRoomReq,
    ResolvePathRet,
    SessionInfo,
    UpdateMCPConfigNotification,
    UpdateToolListNotification,
)
from a2c_smcp.utils.blob import PutBlobResult, drain_blob, pump_blob
from a2c_smcp.utils.handshake import (
    DEFAULT_HANDSHAKE_TRANSPORTS,
    HANDSHAKE_CONNECT_ERRORS,
    apply_polling_first_guard,
    build_handshake_url,
    build_protocol_version_error,
    extract_4008_payload,
)
from a2c_smcp.utils.logger import ContextLogger, get_logger
from a2c_smcp.utils.mime import is_text_mime
from a2c_smcp.utils.office import (
    OFFICE_JOIN_TIMEOUT,
    log_join_rejection,
    parse_join_ack,
    rejoin_retry_delay,
    resolve_join_failure,
)
from a2c_smcp.utils.reconnect import (
    adisconnect_aborting_reconnect,
    forget_finished_reconnect_task,
    normalize_loop_external_error,
    translate_reconnect_attempt_error,
)

logger = get_logger("agent")


class AsyncSMCPAgentClient(AsyncClient, BaseAgentClient):
    """
    SMCP协议的异步Agent客户端实现
    Asynchronous SMCP protocol Agent client implementation
    """

    def __init__(
        self,
        auth_provider: AgentAuthProvider,
        event_handler: AsyncAgentEventHandler | None = None,
        *args: Any,
        namespace: str = SMCP_NAMESPACE,
        **kwargs: Any,
    ) -> None:
        """
        初始化异步SMCP Agent客户端
        Initialize asynchronous SMCP Agent client

        Args:
            auth_provider (AgentAuthProvider): 认证提供者 / Authentication provider
            event_handler (AsyncAgentEventHandler | None): 异步事件处理器 / Async event handler
            namespace (str): Socket.IO命名空间，默认 ``/smcp``。
                事件处理器注册与后续 emit/call 均使用此值 /
                Socket.IO namespace, default ``/smcp``. Used for handler registration
                and all subsequent emit/call sites.
            *args: AsyncClient构造参数 / AsyncClient constructor arguments
            **kwargs: AsyncClient构造参数 / AsyncClient constructor arguments
        """
        # 分别初始化 AsyncClient 与 BaseAgentClient
        # Initialize AsyncClient and BaseAgentClient respectively
        AsyncClient.__init__(self, *args, **kwargs)
        BaseAgentClient.__init__(self, auth_provider=auth_provider, event_handler=event_handler)

        # 实例级命名空间 / Per-instance namespace
        self._namespace = namespace

        # 注册事件处理器
        # Register event handlers
        self.register_event_handlers()

    @property
    def namespace(self) -> str:
        """
        返回当前实例使用的 Socket.IO 命名空间
        Return the Socket.IO namespace used by this instance
        """
        return self._namespace

    async def emit(self, event: str, data: Any = None, namespace: str | None = None, callback: Any = None) -> None:
        """
        异步发送事件，包含事件验证逻辑
        Async send event with event validation logic

        Args:
            event (str): 事件名称 / Event name
            data (Any): 事件数据 / Event data
            namespace (Optional[str]): 命名空间 / Namespace
            callback (Any): 回调函数 / Callback function
        """
        # 验证事件合法性
        # Validate event legality
        self.validate_emit_event(event)

        # 调用 AsyncClient 的 emit 方法
        # Call AsyncClient's emit method
        # v0.5.0 审查 Y5：未显式传入 ⇒ 实例命名空间（与 Computer 侧一致）。上游 ``namespace or '/'`` 会把
        # ``None`` 落到根命名空间 ⇒ 文档标准写法 ``join_office(office, name)`` 抛 ``BadNamespaceError``。
        # Fall back to the instance namespace (upstream would route ``None`` to ``/``).
        await AsyncClient.emit(self, event, data, namespace or self._namespace, callback)

    async def call(self, event: str, data: Any = None, namespace: str | None = None, timeout: int = 60) -> Any:
        """
        异步调用事件并等待响应
        Async call event and wait for response

        Args:
            event (str): 事件名称 / Event name
            data (Any): 事件数据 / Event data
            namespace (Optional[str]): 命名空间 / Namespace
            timeout (int): 超时时间 / Timeout duration

        Returns:
            Any: 响应数据 / Response data
        """
        # 验证事件合法性
        # Validate event legality
        self.validate_emit_event(event)

        # 调用 AsyncClient 的 call 方法
        # Call AsyncClient's call method
        # v0.5.0 审查 Y5：同 emit —— 未显式传入 ⇒ 实例命名空间 / fall back to the instance namespace
        return await AsyncClient.call(self, event, data, namespace or self._namespace, timeout)

    # 事件合法性校验复用 BaseAgentClient.validate_emit_event
    # Reuse BaseAgentClient.validate_emit_event for event validation

    async def connect(self, *args: Any, **kwargs: Any) -> None:
        """
        覆盖上游 ``connect``：重连循环内的握手失败规整（v0.5.0 审查 Y10）。

        上游重连循环以本方法做每次尝试，且**只吞** ``ConnectionError`` / ``ValueError``。4008 在这里本是
        ``ConnectionError`` ⇒ 被吞掉后**无限重试**（``reconnection_attempts`` 缺省 0 = 不限），违反 versioning.md
        §4「不得静默重试」。故重连循环内识别到 4008 即中止重连（下一拍触发 ``__disconnect_final`` ⇒ 既有钩子
        清入房意图），ERROR 日志可感。首连 / 宿主手工连接的行为不变（4008 仍由 :meth:`connect_to_server`
        还原为 ``ProtocolVersionError``）。
        Inside socketio's reconnect loop a 4008 aborts reconnection instead of retrying forever.
        #316 补充：重连循环内**传输层异常族**（provider 在 ``connect()`` 内求值可抛 ``TimeoutError`` /
        ``httpx`` 等）同样规整为 ``ConnectionError`` 让重试继续（次数受 ``reconnection_attempts`` 控制，
        缺省 0 = 不限）；首连 / 宿主手工连接与编程错误原样透传（``RuntimeError`` 走既有 HANDSHAKE 分支）。
        #316: transport-family errors raised inside the reconnect loop are normalized to
        retryable ``ConnectionError``; first connects and programming errors propagate raw.
        """
        # 残留的「已结束重连任务」会让本次连接之后的掉线永不自动重连（见 forget_finished_reconnect_task）
        forget_finished_reconnect_task(self)
        try:
            await AsyncClient.connect(self, *args, **kwargs)
        except HANDSHAKE_CONNECT_ERRORS as e:
            loop_error = translate_reconnect_attempt_error(self, e, logger)
            if loop_error is None or loop_error is e:
                raise
            raise loop_error from e
        except Exception as e:  # noqa: BLE001 - 仅规整**重连循环内的传输层异常**；其余原样透传
            # #316：provider 的 ``get_connection_headers`` 等**在 connect() 内求值**的回调可能抛出传输层
            # 异常（``TimeoutError`` / ``httpx.ConnectError`` / ``requests.exceptions.ConnectionError`` 等）。
            # 上游重连循环只吞 ``ConnectionError`` / ``ValueError``，漏网会杀死重连任务、``__disconnect_final``
            # 不触发 ⇒ 客户端永久失联。故仅对**重连循环内的传输族异常**规整为 ``ConnectionError`` 让重试
            # 继续（helper 内留 sanitized WARNING）；首连 / 宿主手工连接、以及非传输族编程错误（``TypeError``
            # 等）一律原样逃出——可见优于无限静默重试。/ Transport-family errors only, loop only; keep bugs loud.
            loop_error = normalize_loop_external_error(self, e, logger)
            if loop_error is None:
                raise
            raise loop_error from e

    async def disconnect(self) -> None:
        """
        断开连接，并**中止**进行中的自动重连（v0.5.0 审查 🔴5）。

        上游 ``disconnect()`` 在重连窗口内是**空操作**（namespaces 已清空、eio 已断开；不置中止位、不触发钩子）
        ⇒ 意图不清、重连不停，稍后自动回到旧房。故宿主在重连窗口内断开时，先走会话边界并清意图（手工断开是
        最后的声明），再中止重连并等其收敛；若在途那次尝试恰好成功，再真正断开。其余情形（已连接 / 上游在
        重连任务内部的自清理 / 空闲）原样走上游。
        Disconnect, aborting an in-progress auto-reconnect (upstream ``disconnect()`` is a no-op there).
        """
        await adisconnect_aborting_reconnect(
            self,
            lambda: AsyncClient.disconnect(self),
            lambda: self._begin_office_session(drop_desired=True),
        )

    async def connect_to_server(
        self,
        url: str,
        namespace: str | None = None,
        **kwargs: Any,
    ) -> None:
        """
        异步连接到SMCP服务器
        Async connect to SMCP server

        Args:
            url (str): 服务器URL / Server URL
            namespace (str | None): 命名空间；不传则沿用构造器传入的实例命名空间。
                若显式传入新值，会同步更新实例命名空间并重新注册事件处理器，确保事件
                订阅在正确的命名空间生效 /
                Namespace; fall back to the instance namespace if omitted. When a new
                value is provided explicitly, the instance namespace is updated and event
                handlers are re-registered so that subscriptions bind to the right namespace.
            **kwargs: 连接参数 / Connection parameters。
                其中 ``auth`` / ``headers`` 默认由 provider 的 bound method 提供，由 python-socketio 在每次
                建链 / connect 尝试时求值（#316；token 轮换后可自动刷新）。显式传入会**覆盖** provider
                （provider 对应方法不再被调用），但显式值是**一次性静态值**，会被 socketio 缓存并在自动重连时
                原样复用——需要轮换凭据时不要用显式值。
                ``auth`` / ``headers`` default to the provider bound methods (re-evaluated per attempt, #316);
                explicit values override the provider and are static (reused on every auto-reconnect).
        """
        # 若显式指定命名空间且与实例当前值不同，则更新并重新注册事件处理器
        # If explicit namespace differs from instance, update and re-register handlers
        if namespace is not None and namespace != self._namespace:
            self._namespace = namespace
            self.register_event_handlers()

        # 协议 MUST：自动从 PROTOCOL_VERSION 常量拼接 a2c_version（保留调用方既有 query）
        # Protocol MUST: auto-append a2c_version from the PROTOCOL_VERSION constant (preserving caller query)
        handshake_url = build_handshake_url(url, PROTOCOL_VERSION)

        # 合并连接参数；transports 默认 polling 优先以保 4008 HTTP body 可读（调用方可覆盖）
        # Merge connect params; default transports polling-first so the 4008 HTTP body is readable (caller may override)
        #
        # #316：``auth`` / ``headers`` 传 **provider bound method**（callable），由 python-socketio 在
        # **每次建链 / connect 尝试时**求值——旧行为在此一次性求值静态 dict，自动重连会原样复用
        # 过期凭据（token TTL 到期后持续 ``auth_failed`` → namespace 未连上 → ``BadNamespaceError``）。
        # 求值时机（协议/SDK 契约）：``headers`` 每次 ``connect()`` 起点；``auth`` 每次成功建立
        # Engine.IO 连接（namespace CONNECT 之前）；未建链的尝试不调用 provider。
        # provider 异常在连接期原生透传（不在此急切调用）。``**kwargs`` 保持末尾：调用方显式传
        # ``auth=`` / ``headers=`` 时**覆盖** bound method（此时 provider 不再被调用——行为变化，见文档）。
        # #316: pass the provider bound methods so socketio re-evaluates them on every attempt.
        connect_kwargs = {
            "auth": self.auth_provider.get_connection_auth,
            "headers": self.auth_provider.get_connection_headers,
            "namespaces": [self._namespace],
            "transports": DEFAULT_HANDSHAKE_TRANSPORTS,
            **kwargs,
        }

        # 协议 §1 polling-first MUST 护栏（统一接线，详见 handshake.apply_polling_first_guard）
        # Protocol §1 polling-first MUST guard (unified wiring)
        connect_kwargs["transports"] = apply_polling_first_guard(connect_kwargs.get("transports"), logger)

        logger.info(f"Connecting to SMCP server at {url} (a2c_version={PROTOCOL_VERSION})")
        try:
            await self.connect(handshake_url, **connect_kwargs)
        except HANDSHAKE_CONNECT_ERRORS as e:
            payload = extract_4008_payload(e)
            if payload is None:
                # 非协议版本错误：保持原异常 / not a version error: preserve the original exception
                raise
            # 协议 §4 MUST：先主动断开再抛异常，防止底层库自动重连触发 4008 死循环
            # Protocol §4 MUST: proactively disconnect before raising (anti reconnect-loop)
            await self.disconnect()
            raise build_protocol_version_error(payload) from e
        logger.info("Connected to SMCP server successfully")

    async def emit_tool_call(
        self,
        computer: str,
        tool_name: str,
        params: dict,
        timeout: int,
        cancel: CancelSignal | None = None,
    ) -> CallToolResult:
        """
        异步发起SMCP工具调用
        Async initiate SMCP tool call

        #209 取消入口 / Cancel entry (#209):
            宿主传入 ``cancel`` 即可中断一次**在途**工具调用（如用户点「停止」）。语义由协议
            `events.md §server:tool_call_cancel`（protocol#58 / PR#60）冻结：

            1. **仅投递信号** —— 信号置位后发出 ``server:tool_call_cancel``，随后**继续等待原
               ``client:tool_call`` 的 ack**，以该 ack 为终态；**不**本地提早返回。Computer 未中断时
               须**等满本次调用自身的 ``timeout``**（协议不保证提前返回）。
            2. **不冒充 Computer** —— **不**本地合成 ``meta.a2c_cancelled``（该标记仅由 Computer 产出）。
            3. **如实透出** —— 终态按 ack 的结果级 ``meta`` 分类，用
               :func:`~a2c_smcp.agent.types.classify_tool_call_outcome` 读取；
               **不得**依据「本端已发出取消信号」改写终态。

            故「已请求取消」 **不是**「已取消」的充分条件：取消是协作式的，``req_id`` 命中不到时
            Computer 静默忽略，该次调用可能照常返回正常结果，或（未中断且自身超时到点）以
            ``meta.a2c_timeout`` 收尾 —— 后者即「取消未被确认」。

            ``cancel`` 契约见 :class:`~a2c_smcp.agent.types.CancelSignal`：**只要求** ``is_set()``，
            实现一律轮询（不假定存在可 await 的 ``wait``）。``asyncio.Event.set()`` **非线程安全**，
            宿主若在非事件循环线程置位须 ``loop.call_soon_threadsafe(event.set)``；
            ``threading.Event`` 或任意仅含 ``is_set()`` 的对象可直接跨线程置位。

            Cancel entry: pass ``cancel`` to interrupt an in-flight tool call. Only the signal is
            delivered — the original ack remains the sole terminal-state source.

        v0.2.1 二进制一致性 / Binary consistency:
            返回前扫描 ``CallToolResult.content``，命中 ``_meta.a2c_blob_handle`` 的 content item
            **自动** :func:`drain_blob` 还原全量字节、回填 ``data`` (ImageContent) 或 ``blob``
            (EmbeddedResource.BlobResourceContents)，并清理 ``_meta`` 中的 ``a2c_*`` 字段——确保
            上层拿到的是与小图内联路径**完全等价**的 ``CallToolResult``。
            **不实现 = 大二进制工具结果静默变空**（协议关键破坏性点）。

            Pre-return: scan ``CallToolResult.content`` and **automatically** drain items carrying
            ``_meta.a2c_blob_handle`` so callers see binary-equivalent ``CallToolResult`` regardless
            of inline-vs-handle routing. Skipping this would silently empty large binary outputs.

        协议依据 / Protocol: blob-transfer.md §5 (生产者通道接入契约) +
        data-structures.md §BlobHandle (载体随响应结构而异表).

        Args:
            computer (str): 远程计算机名称 / Remote computer name
            tool_name (str): 工具名称 / Tool name
            params (dict): 工具调用参数 / Tool call parameters
            timeout (int): 超时时间 / Timeout duration
            cancel (CancelSignal | None): 宿主取消信号（**只要求** ``is_set()``）/ host cancel signal.

        Returns:
            CallToolResult: MCP协议工具调用结果（二进制旁路已还原）/ Result with binary sideband resolved.

        Raises:
            TypeError: ``cancel`` 非空但不满足 :class:`CancelSignal`（无 ``is_set()``）。
                这是本方法唯一的非返回路径（调用方传参错误，不做静默降级）。
        """
        req = self.create_tool_call_request(computer, tool_name, params, timeout)
        ctx = ContextLogger(logger, {"computer": computer, "tool": tool_name, "req_id": req["req_id"]})

        # #209：宿主信号 → 至多一次 server:tool_call_cancel 广播。watcher 只投递信号，不参与 await。
        gate = CancelSendGate()
        watcher = self._start_cancel_watcher(cancel, gate, req["req_id"], self._namespace)

        try:
            ctx.debug("Calling tool")
            res = await self.call(TOOL_CALL_EVENT, req, timeout=timeout, namespace=self._namespace)
            # 协议级错误（如 #99 目标 Computer 不存在 → flat ErrorPayload(404)）→ 抛 SMCPProtocolError，
            # 由下方专门分支转成干净 isError 结果（与 6 个 get_* 方法的 raise_for_error_payload 调用点一致）。
            # Protocol errors (e.g. #99 computer-not-found → flat ErrorPayload(404)) → raise, handled below.
            raise_for_error_payload(res)
            # v0.2.1：返回前 drain content items 的 _meta.a2c_blob_handle / drain binary sideband pre-return
            res = await self._resolve_tool_call_binary_sideband(res, computer)
            return CallToolResult.model_validate(res, by_name=True)

        except TOOL_CALL_TIMEOUT_ERRORS:
            # 发送取消请求（幂等：宿主信号已广播过则不再重复——闸门保证至多一次）
            # Send cancel request (idempotent: the gate allows at most one broadcast per call)
            if gate.try_claim():
                await self._abroadcast_tool_call_cancel(req["req_id"], self._namespace)
            return self.handle_tool_call_timeout(req["req_id"])

        except SMCPProtocolError as e:
            # 协议级错误（如 #99 的 404 Computer 不存在）→ 干净 isError 结果；不透传 details（防泄露，见 errors.py），
            # 不打 error 级栈噪声；保持 emit_tool_call「始终返回 CallToolResult、不抛出」契约。
            # Protocol error (e.g. #99 404 computer-not-found) → clean isError result; no details leak, no stack noise.
            ctx.warning(f"Tool call protocol error: {e}")
            return CallToolResult(
                content=[TextContent(text=f"工具调用失败 / Tool call failed: {e}", type="text")],
                isError=True,
            )

        except Exception as e:
            ctx.error(f"Tool call failed: {e}", exc_info=True)
            return CallToolResult(
                content=[TextContent(text=f"工具调用失败 / Tool call failed: {str(e)}", type="text")],
                isError=True,
            )

        finally:
            # ``stop()`` 内部先「关门」（抢占广播权）再叫停 —— 单一收口缝，杜绝「已返回后迟到广播」。
            # ``stop()`` seals the gate then tears down: the single seam guaranteeing no late broadcast.
            if watcher is not None:
                await watcher.stop()

    async def get_tools_from_computer(self, computer: str, timeout: int = 20) -> GetToolsRet:
        """
        异步从指定计算机获取工具列表
        Async get tools list from specified computer

        Args:
            computer (str): 计算机名称 / Computer Name
            timeout (int): 超时时间 / Timeout duration

        Returns:
            GetToolsRet: 工具列表响应 / Tools list response
        """
        req = self.create_get_tools_request(computer)

        try:
            logger.debug(f"Getting tools from computer {computer}")
            response = await self.call(GET_TOOLS_EVENT, req, namespace=self._namespace, timeout=timeout)
            # 路由层 flat ErrorPayload（400 / 403 / 404 / 4103，#216）先于 req_id 校验解码，否则被误报为「req_id 不匹配」
            # Decode routing-layer flat ErrorPayloads first, or they surface as a misleading req_id mismatch (#216)
            raise_for_error_payload(response)

            # 验证响应
            # Validate response
            if response.get("req_id") != req["req_id"]:
                raise ValueError("Invalid response with mismatched req_id")

            return GetToolsRet(tools=response.get("tools", []), req_id=response["req_id"])

        except Exception as e:
            logger.error(f"Failed to get tools from computer {computer}: {e}", exc_info=True)
            raise

    async def get_config_from_computer(self, computer: str, timeout: int = 20) -> GetComputerConfigRet:
        """
        异步从指定计算机获取 MCP 配置（servers 键 = bundle_id，协议 #18）（#149）
        Async get MCP config from the specified computer (servers keyed by bundle_id) (#149)

        Args:
            computer (str): 计算机名称 / Computer Name
            timeout (int): 超时时间 / Timeout duration

        Returns:
            GetComputerConfigRet: 配置响应（``servers[bundle_id]`` + 可选 ``inputs``）/ Config response.

        备注 / Notes:
            ``GetComputerConfigRet`` 无 ``req_id`` 字段、``on_get_config`` 也不 echo req_id，故**不做** req_id 校验
            （与 get_tools / get_resources 不同）。Computer 的 ``on_get_config`` 虽无 flat ErrorPayload 路径，但 **Server 路由层**
            会回 ``400`` / ``403`` / ``404`` / ``4103``（#216）⇒ 仍须 raise_for_error_payload，否则错误被读成「零个 server」。
        """
        req = self.create_get_config_request(computer)
        logger.debug(f"Getting config from computer {computer}")
        response = await self.call(GET_CONFIG_EVENT, req, namespace=self._namespace, timeout=timeout)
        # 路由层 flat ErrorPayload（400 / 403 / 404 / 4103，#216）⇒ 抛 SMCPProtocolError；否则会被下方
        # ``response.get("servers", {})`` 静默当成「零个 server」的成功（假成功）。
        # Decode routing-layer ErrorPayloads, which would otherwise read as a config with zero servers (#216).
        raise_for_error_payload(response)
        ret: GetComputerConfigRet = {"servers": response.get("servers", {})}
        if response.get("inputs") is not None:
            ret["inputs"] = response["inputs"]
        return ret

    def register_event_handlers(self) -> None:
        """
        注册SMCP协议事件处理器
        Register SMCP protocol event handlers
        """
        self.on(ENTER_OFFICE_NOTIFICATION, self._on_computer_enter_office, namespace=self._namespace)
        self.on(LEAVE_OFFICE_NOTIFICATION, self._on_computer_leave_office, namespace=self._namespace)
        self.on(UPDATE_CONFIG_NOTIFICATION, self._on_computer_update_config, namespace=self._namespace)
        self.on(UPDATE_DESKTOP_NOTIFICATION, self._on_desktop_updated, namespace=self._namespace)
        # v0.2.1 SKILL 集合更新自动重拉（仿 notify:update_*）/ v0.2.1 auto-refresh on SKILL set change
        self.on(UPDATE_SKILLS_NOTIFICATION, self._on_skills_updated, namespace=self._namespace)
        # #127 MCP 运行期工具集变化自动重拉（仿 notify:update_config）/ #127 auto-refresh on runtime tool-set change
        self.on(UPDATE_TOOL_LIST_NOTIFICATION, self._on_computer_update_tool_list, namespace=self._namespace)
        # #203 引擎级 namespace 生命周期钩子（自动重连后回房）。两个 handler 刻意写成**同步函数**：
        # engineio 以 run_async=False 内联触发 'disconnect'，在其中 await 会卡住拆链。
        # Engine-level namespace hooks (#203), deliberately sync — 'disconnect' is dispatched inline.
        self.on("connect", self._on_namespace_connect, namespace=self._namespace)
        self.on("disconnect", self._on_namespace_disconnect, namespace=self._namespace)
        self.on("__disconnect_final", self._on_namespace_disconnect_final, namespace=self._namespace)

    # ── #203 Office 成员关系：自动回房（与 Computer 侧同构）──────────────────────────────────

    def _on_namespace_connect(self) -> None:
        """
        namespace (重)连接钩子：desired 仍在则调度自动回房。**必须零 await**。

        Namespace (re)connect hook: schedule the office replay while a desired membership remains.

        会话边界（#217 裁决 5）：推进 generation 与会话纪元、作废随会话销毁的已确认成员关系；意图
        保留（待重放）。Agent 显式 ``join_office`` 自 #218 起也等 ACK，但房间成员关系仍随会话销毁
        （服务端 ``on_disconnect`` 会退房并清 ``session["office_id"]``），故重连后必须由客户端重放。
        Room membership is session-scoped, so a reconnected namespace must replay the join.

        甩任务而非内联 await：本钩子被 ``_handle_connect`` 内联 await，其后才 ``_connect_event.set()``；
        内联等 ACK 会推迟连接完成信号，且钩子内抛异常会让它永不执行。/ Detached task because the hook
        is awaited inline before ``_connect_event.set()``.

        守卫用 ``self._namespace in self.namespaces`` 而非 ``self.connected``（后者在 connect() 返回后
        才置位，早于本任务第一步）。/ Guard on the registered namespace, not ``self.connected``.
        """
        self._begin_office_session(drop_desired=False)
        desired = self._desired_office
        if desired is None:
            return
        self._office_rejoin_task = asyncio.create_task(self._arejoin_office(desired, self._office_generation))

    def _on_namespace_disconnect(self, reason: str | None = None) -> None:
        """namespace 断连钩子：按原因决定回房意图去留。**必须零 await**（内联触发路径）。

        仅"传输中断且底层会自动重连"保留意图；手工断开 / 服务端踢出 / 未启用重连一律清空。
        Retained only for a transport error that will be retried; every other reason clears it.

        两种分支都走会话边界（推进 generation / 会话纪元 + 清已确认房号）：成员关系属于会话，断开即
        销毁，重连后的新 SID 从未加入过该房——要重新成为成员必须靠回放成功时重新落账。
        Both branches begin a new session: the confirmed membership is session-scoped.
        """
        if reason == self.reason.TRANSPORT_ERROR and self.reconnection:
            self._begin_office_session(drop_desired=False)
            return
        self._begin_office_session(drop_desired=True)

    def _on_namespace_disconnect_final(self) -> None:
        """重连彻底放弃 → 会话边界 + 清空回房意图。**必须零 await**。"""
        self._begin_office_session(drop_desired=True)

    async def _arejoin_office(self, desired: tuple[str, str], generation: int) -> None:
        """
        自动回房：重放 ``server:join_office`` 并校验 ACK；瞬态冲突按预算做**有界退避重试**。

        Replay ``server:join_office`` on the fresh namespace and validate its ack, retrying the transient
        conflicts within a bounded backoff budget (#212).

        与显式 ``join_office`` 共用同一张**失败效应表**与同一个**日志产出者**（#217 同态口径）：
        校验类拒绝 ⇒ 意图回退到已确认房；其余（提交后失败 / 未获裁决 / 传输层失败）⇒ 双清空。两路径起点
        不同（重放前断连已清 ``_confirmed_office`` ⇒ 回退目标为 ``None``），但裁决与文案逐字一致。
        Shares the failure-effect matrix and the log producer with the explicit join.

        **重试语义（#212）**：被 ``4101`` 拒时按 :func:`a2c_smcp.utils.office.rejoin_retry_delay`
        退避重试——静默断线后服务端要等自身心跳超时才回收旧会话（socket.io 默认可达 45s），这段时间的
        重放必然撞上那两道检查。预算 = ``office_rejoin_retry_budget``（默认 45s，覆盖该窗口）。
        **退避期间放锁**：每次尝试各取一次 ``_office_op_lock``（整段持锁会让 office 操作互斥被预算占满，
        #217 补正 §三）；预算耗尽才落失败效应与 ERROR 日志（文案与显式路径逐字相同）。
        Retries only the transient 4101, releasing the op-lock between attempts; the failure effect
        and the shared ERROR log land only when the budget is exhausted.

        **上界** = 预算 + 一次 :data:`a2c_smcp.utils.office.OFFICE_JOIN_TIMEOUT`：末次尝试可在预算边界上
        发起，其 ACK 仍等到自己的有界超时。其余码（``4106`` / ``500`` / 未知码 / 无码 / 传输层失败）
        **不重试**。结果只在 generation 仍新鲜时落到状态上——退避期间被更新的操作或会话边界抢先 ⇒
        中止且不再发包。/ The bound is budget + one bounded ack wait; every attempt re-checks the guard
        inside the lock, so a supersession during the backoff aborts the loop silently.
        """
        session = self._office_session
        # 预算 = 墙钟上界（起点 = 回放起点）。``<= 0``（含负值配置）⇒ 不重试，退化回单次尝试。
        deadline = time.monotonic() + max(0.0, self.office_rejoin_retry_budget)
        attempt = 0
        while True:
            async with self._office_op_lock:
                if generation != self._office_generation or self._desired_office != desired:
                    return  # 已被更新的操作接管 / superseded
                if self._namespace not in self.namespaces:
                    return  # 连接又断了：交给下一次 connect 钩子
                office_id, agent_name = desired
                try:
                    result = await self.call(
                        JOIN_OFFICE_EVENT,
                        EnterOfficeReq(office_id=office_id, role="agent", name=agent_name),
                        namespace=self._namespace,
                        timeout=OFFICE_JOIN_TIMEOUT,
                    )
                except Exception as e:
                    if generation != self._office_generation or self._desired_office != desired:
                        return
                    effect = resolve_join_failure(None, confirmed=self._confirmed_office)
                    self._desired_office, self._confirmed_office = effect.desired, effect.confirmed
                    logger.error(f"自动重新加入 Office 失败: {office_id} - {e}")
                    return
                verdict = parse_join_ack(result)
                if verdict.ok and session == self._office_session:
                    # 成功是对服务端**事实**的陈述 ⇒ 无视操作抢占（#213），但受会话纪元约束（S11：
                    # 手工断开与回放落账同拍时，陈旧的「已确认」不得复活）
                    self._confirmed_office = desired
                if generation != self._office_generation or self._desired_office != desired:
                    return  # 结果已作废：除上面「已成事实」的落账外，不得改动 desired / 日志
                if verdict.ok:
                    logger.info(f"已自动重新加入 Office: {office_id}")
                    return
                delay = rejoin_retry_delay(verdict, attempt=attempt, remaining=deadline - time.monotonic())
                if delay is None:
                    confirmed_before = self._confirmed_office
                    effect = resolve_join_failure(verdict, confirmed=confirmed_before)
                    self._desired_office, self._confirmed_office = effect.desired, effect.confirmed
                    if attempt:
                        # 与共享 ERROR 分开：ERROR 文案须与显式路径逐字相同（#219 同态口径），
                        # 「重试过几次」是回放路径独有的上下文。/ Kept apart from the shared ERROR text.
                        logger.warning(
                            f"自动回房重试耗尽（共 {attempt + 1} 次尝试）: {office_id} - code={verdict.code}"
                        )
                    # 带协议码：4101 是重连撞旧会话（旧会话仍占席位）的**瞬态**冲突（重试预算见
                    # ``office_rejoin_retry_budget``），无码则是「未获裁决」（形状不认识 / 空响应）。
                    log_join_rejection(
                        office_id,
                        verdict,
                        confirmed_name=confirmed_before[1] if confirmed_before else None,
                    )
                    return
                attempt += 1
                logger.debug(
                    f"自动回房遇到瞬态冲突，{delay:.1f}s 后重试（第 {attempt} 次尝试）: "
                    f"{office_id} - code={verdict.code}"
                )
            # 退避必须在锁外：预算内逐次取/放锁（#217 补正 §三）
            await asyncio.sleep(delay)

    async def _on_computer_enter_office(self, data: EnterOfficeNotification) -> None:
        """
        处理Computer加入办公室事件的内部方法
        Internal method to handle Computer enter office event
        """
        try:
            # 使用父类的异步处理方法
            # Use parent class async handling method
            await self.handle_computer_enter_office(data)

            # 自动获取工具列表
            # Automatically get tools list
            computer = self.validate_office_data(data)
            tools_response = await self.get_tools_from_computer(computer)
            await self.process_tools_response(tools_response, computer)

        except Exception as e:
            logger.error(f"Error in _on_computer_enter_office: {e}", exc_info=True)

    async def _on_computer_leave_office(self, data: LeaveOfficeNotification) -> None:
        """
        处理Computer离开办公室事件的内部方法
        Internal method to handle Computer leave office event
        """
        try:
            # 使用父类的异步处理方法
            # Use parent class async handling method
            await self.handle_computer_leave_office(data)

        except Exception as e:
            logger.error(f"Error in _on_computer_leave_office: {e}", exc_info=True)

    async def _on_computer_update_config(self, data: UpdateMCPConfigNotification) -> None:
        """
        处理Computer更新配置事件的内部方法
        Internal method to handle Computer update config event
        """
        try:
            # 使用父类的异步处理方法
            # Use parent class async handling method
            await self.handle_computer_update_config(data)

            # 重新获取工具列表
            # Re-get tools list
            computer = data["computer"]
            tools_response = await self.get_tools_from_computer(computer)
            await self.process_tools_response(tools_response, computer)

        except Exception as e:
            logger.error(f"Error in _on_computer_update_config: {e}", exc_info=True)

    async def _on_computer_update_tool_list(self, data: UpdateToolListNotification) -> None:
        """
        处理Computer工具列表更新事件的内部方法（#127）
        Internal handler for a Computer's tool-list-changed event (#127)

        镜像 ``_on_computer_update_config`` 的三段式：先派发预清回调 ``on_computer_update_tool_list``
        （供消费方清理旧工具，见 base.handle_computer_update_tool_list），再全量回拉 ``client:get_tools``，
        最后经 ``process_tools_response`` 触发 ``on_tools_received`` 重加。纯 MCP 运行期工具增删
        （不伴随 config 变更）由此在 Agent 侧可见。

        Mirrors ``_on_computer_update_config``: pre-clean hook → full refetch → ``on_tools_received`` re-add.
        """
        try:
            # 使用父类的异步处理方法（预清回调）
            # Use parent class async handling method (pre-clean hook)
            await self.handle_computer_update_tool_list(data)

            # 重新获取工具列表
            # Re-get tools list
            computer = data["computer"]
            tools_response = await self.get_tools_from_computer(computer)
            await self.process_tools_response(tools_response, computer)

        except Exception as e:
            logger.error(f"Error in _on_computer_update_tool_list: {e}", exc_info=True)

    async def get_desktop_from_computer(
        self,
        computer: str,
        *,
        size: int | None = None,
        window: str | None = None,
        timeout: int = 20,
    ) -> GetDeskTopRet:
        """
        异步从指定计算机获取桌面信息
        Async get desktop from specified computer
        """
        req = self.create_get_desktop_request(computer, size=size, window=window)
        logger.debug(f"Getting desktop from computer {computer}, size={size}, window={window}")
        response = await self.call(GET_DESKTOP_EVENT, req, namespace=self._namespace, timeout=timeout)
        # 路由层 flat ErrorPayload 先于 req_id 校验解码（#216）/ decode routing-layer ErrorPayloads first (#216)
        raise_for_error_payload(response)
        if response.get("req_id") != req["req_id"]:
            raise ValueError("Invalid response with mismatched req_id for desktop")
        return GetDeskTopRet(desktops=response.get("desktops", []), req_id=response["req_id"])

    async def get_resources(
        self,
        computer: str,
        mcp_server: str,
        cursor: str | None = None,
        timeout: int = 20,
    ) -> GetResourcesRet:
        """
        异步：透明转发获取指定 Computer 上某 MCP Server 的资源列表（含 cursor 翻页）。
        Async: transparently get a MCP Server's resource list on the target Computer (with cursor pagination).

        SDK **不**自动遍历翻页——cursor 由调用方控制：首次传 ``None``，响应含 ``next_cursor``
        时由调用方决定是否带该 cursor 继续请求（协议指南 §5.3 第 3 点）。
        The SDK does **not** auto-paginate — the cursor is caller-controlled: pass ``None`` first;
        when the response carries ``next_cursor`` the caller decides whether to request again with it
        (protocol guide §5.3 #3).

        Args:
            computer (str): 目标 Computer 名称 / Target Computer name
            mcp_server (str): 目标 MCP Server 的 bundle_id（= get_config servers 字典 key，协议 #18）/ Target server bundle_id
            cursor (str | None): MCP 标准翻页游标；首次传 None / MCP pagination cursor; None for first page
            timeout (int): 超时时间（秒）/ Timeout in seconds

        Returns:
            GetResourcesRet: 资源页（含可选 next_cursor）/ Resource page (with optional next_cursor)

        Raises:
            SMCPProtocolError: ``4014`` MCP Server 未注册 / ``4015`` 未声明 ``resources`` 能力
            ValueError: 响应 ``req_id`` 不匹配 / mismatched response ``req_id``
        """
        req = self.create_get_resources_request(computer, mcp_server, cursor)
        logger.debug(f"Getting resources from computer {computer}, mcp_server={mcp_server}, cursor={cursor}")
        response = await self.call(GET_RESOURCES_EVENT, req, namespace=self._namespace, timeout=timeout)
        # flat ErrorPayload（4014 / 4015）→ 抛 SMCPProtocolError / raise SMCPProtocolError on flat ErrorPayload
        raise_for_error_payload(response)
        if response.get("req_id") != req["req_id"]:
            raise ValueError("Invalid response with mismatched req_id for resources")
        ret: GetResourcesRet = {
            "resources": response.get("resources", []),
            "req_id": response["req_id"],
        }
        if response.get("next_cursor") is not None:
            ret["next_cursor"] = response["next_cursor"]
        return ret

    async def _on_desktop_updated(self, data: dict) -> None:
        """
        处理桌面更新通知：默认自动拉取一次桌面。
        Handle desktop updated notification: automatically fetch desktop once.
        """
        try:
            computer = data.get("computer")
            if not computer:
                logger.warning("UPDATE_DESKTOP_NOTIFICATION missing 'computer'")
                return
            ret = await self.get_desktop_from_computer(computer)
            # 复用基类同步处理器（仅日志），未来可扩展异步回调
            self.process_desktop_response(ret, computer)
        except Exception as e:
            logger.error(f"Error handling desktop updated notification: {e}", exc_info=True)

    async def get_skills(self, computer: str, timeout: int = 20) -> GetSkillsRet:
        """异步获取目标 Computer 的 SKILL 清单（v0.2.1，轻量元数据，不含 SKILL.md body）.

        Async get the target Computer's SKILL inventory (lightweight metadata, no SKILL.md body).

        协议依据 / Protocol: events.md §client:get_skills；data-structures.md §GetSkillsRet.

        Raises:
            SMCPProtocolError: ``4014`` SKILL ``name`` 复用（Computer 端 Registry 异常等罕见路径）
            ValueError: 响应 ``req_id`` 不匹配
        """
        req = self.create_get_skills_request(computer)
        logger.debug(f"Getting skills from computer {computer}")
        response = await self.call(GET_SKILLS_EVENT, req, namespace=self._namespace, timeout=timeout)
        raise_for_error_payload(response)
        if response.get("req_id") != req["req_id"]:
            raise ValueError("Invalid response with mismatched req_id for skills")
        ret: GetSkillsRet = {"skills": response.get("skills", []), "req_id": response["req_id"]}
        return ret

    async def get_skill(
        self,
        computer: str,
        name: str,
        rel_path: str | None = None,
        timeout: int = 30,
    ) -> GetSkillRet:
        """异步获取 SKILL 包内单个资源（v0.2.1）.

        响应分支自动还原 / Response branches auto-resolved:
          - 文本内联 ``body`` → 直接返回（含 ``body`` 字段）
          - 二进制或过大文本 ``blob_handle`` → **自动**通过 :func:`drain_blob` 拉取全量字节，
            填回 ``body`` 字段（base64 解码后的字节用 ``latin-1`` 还原为 str 不安全；故仅文本类
            MIME 才会回填 ``body``；二进制 MIME 保留 ``blob_handle`` 供调用方走 :func:`get_blob`
            或 :func:`drain_blob` 自取字节）.

        Branches: inline ``body`` returned as-is; ``blob_handle`` auto-drained via :func:`drain_blob`,
        text MIME fills ``body``, binary MIME keeps ``blob_handle`` for caller's byte handling.

        协议依据 / Protocol: events.md §client:get_skill；data-structures.md §GetSkillRet
        （``body`` 与 ``blob_handle`` 恰一存在）.

        Raises:
            SMCPProtocolError: ``4014`` name 未命中 / ``4016`` name 格式非法 / ``4017`` rel_path 不可达
        """
        req = self.create_get_skill_request(computer, name, rel_path)
        logger.debug(f"Getting skill {name!r} rel_path={rel_path!r} from computer {computer}")
        response = await self.call(GET_SKILL_EVENT, req, namespace=self._namespace, timeout=timeout)
        raise_for_error_payload(response)
        if response.get("req_id") != req["req_id"]:
            raise ValueError("Invalid response with mismatched req_id for skill")
        # body / blob_handle 恰一存在；blob_handle 分支按 MIME 决定是否自动 drain 回填 body
        # Exactly one of body / blob_handle. blob_handle branch auto-drains for text MIME only.
        ret: GetSkillRet = dict(response)  # type: ignore[assignment]
        mime_type = str(response.get("mime_type", ""))
        if "blob_handle" in response and "body" not in response and is_text_mime(mime_type):
            payload, _ = await drain_blob(
                self._make_blob_call(),
                computer,
                response["blob_handle"],
            )
            decoded = _sb.decode_text_body(payload)
            if decoded is not None:
                ret["body"] = decoded
                ret.pop("blob_handle", None)
            else:
                # 解码失败保留 blob_handle 让调用方走二进制路径 / Decode failure → keep handle for binary path
                logger.warning(f"get_skill text body decode failed for name={name!r}; keeping blob_handle")
        return ret

    async def get_blob(
        self,
        computer: str,
        blob_handle: str,
        *,
        chunk_offset: int = 0,
        max_chunk_bytes: int | None = None,
        timeout: int = 30,
    ) -> GetBlobRet:
        """异步通用二进制拉取**单块**入口（低层 API）.

        Async generic binary single-chunk pull (low-level API).

        用于需要细粒度控制 ``chunk_offset`` / ``max_chunk_bytes`` 的场景（如自定义并发 drain）.
        For full-blob drain，调用方 SHOULD 使用 :func:`a2c_smcp.utils.blob.drain_blob`.

        协议依据 / Protocol: events.md §client:get_blob；blob-transfer.md §3 (parallel-safe per offset).
        """
        req = self.create_get_blob_request(computer, blob_handle, chunk_offset, max_chunk_bytes)
        logger.debug(f"Getting blob from computer {computer} offset={chunk_offset}")
        response = await self.call(GET_BLOB_EVENT, req, namespace=self._namespace, timeout=timeout)
        raise_for_error_payload(response)
        if response.get("req_id") != req["req_id"]:
            raise ValueError("Invalid response with mismatched req_id for blob")
        return GetBlobRet(**response)

    async def resolve_path(self, computer: str, path: str, *, timeout: int = 30) -> ResolvePathRet:
        """异步按路径读取（v0.5.0 #236 / protocol#65）：规范化 + ``readRoots`` 校验 + stat.

        Resolve a Computer-local path: normalize → ``readRoots`` fence → stat, minting a
        ``blob_handle`` for ``client:get_blob``.

        协议依据 / Protocol: events.md §client:resolve_path；blob-transfer.md §生产者三：按路径读取.
        授权边界 = Computer 端 settings ``readRoots``（默认空 = 不可读，fail-closed）；越界判定先于
        存在性探测，因此 ``readRoots`` 之外的路径一律 ``4020 forbidden``、不泄露存在性。

        失败 / Failures：``4020``（``invalid_path`` / ``forbidden`` / ``not_found`` /
        ``not_a_file``）经 :func:`raise_for_error_payload` 抛 :class:`SMCPProtocolError`；resolve
        成功后拉取期（``get_blob``）的撤权 / 删除走 ``4018``（``forbidden`` / ``gone``）。

        持久引用 / Durable reference：保存 ``computer_id`` + ``canonical_path``（**不是** ``blob_handle``），
        每次读取重新 resolve；仅需变更检测时比对 ``sha256``，不必拉字节.

        Args:
            computer: 目标 Computer 名.
            path: Computer 本地绝对路径（原生或 canonical ``/C:/...`` 形态）.
            timeout: ack 超时（秒）.

        Returns:
            ResolvePathRet: ``canonical_path`` / ``blob_handle`` / ``mime_type`` / ``total_size`` /
                ``sha256`` / ``mtime``（epoch ms）/ ``req_id``.
        """
        req = self.create_resolve_path_request(computer, path)
        logger.debug(f"Resolving path on computer {computer}")
        response = await self.call(RESOLVE_PATH_EVENT, req, namespace=self._namespace, timeout=timeout)
        raise_for_error_payload(response)
        if response.get("req_id") != req["req_id"]:
            raise ValueError("Invalid response with mismatched req_id for resolve_path")
        return cast(ResolvePathRet, response)

    def _make_blob_call(self) -> Any:
        """构造 :func:`drain_blob` 的 ``call`` 适配器（绑定本 client 的 socketio 与 namespace）.

        Build a ``call`` adapter for :func:`drain_blob` bound to this client's socketio + namespace.
        """

        async def _call(computer: str, blob_handle: str, chunk_offset: int, max_chunk_bytes: int) -> dict:
            req = self.create_get_blob_request(computer, blob_handle, chunk_offset, max_chunk_bytes)
            ack = await self.call(GET_BLOB_EVENT, req, namespace=self._namespace)
            return cast(dict, ack)

        return _call

    async def put_blob(
        self,
        computer: str,
        data: bytes,
        *,
        name_hint: str | None = None,
        chunk_size: int | None = None,
        timeout: int = 30,
    ) -> PutBlobResult:
        """异步上行落盘：把 ``data`` 分块推送至 Computer landing root（v0.4.0 #196）.

        Upload bytes to the Computer's landing root (high-level API; protocol SHOULD-wrap).
        首块声明 ``total_size`` / ``sha256`` → ack-paced 顺序发送 → 末块取绝对 ``landing_path``，
        可直接嵌入后续 ``client:tool_call`` 参数（Bash / MCP 工具路径参数）使用。

        协议依据 / Protocol: events.md §client:put_blob；blob-transfer.md §3（in-order / 有界会话）/ §7.
        能力门控 = 自身 minor ≥ 0.4（版本握手 MINOR 严格匹配 + 同房间传递，协议 §3）；首块超时
        → :class:`BlobUploadUnsupportedError`（载荷随异常保留，字节留上下文不落盘——防御性兜底，
        非正式回退路径）。

        Args:
            computer: 目标 Computer 名.
            data: 完整载荷字节（至少 1 字节）.
            name_hint: 建议文件名（Computer 消毒后采用或自定）.
            chunk_size: 单块字节数；缺省 256 KiB（与 Computer clamp 上限一致）.
            timeout: 单块 ack 超时（秒）.

        Returns:
            PutBlobResult: ``landing_path`` / ``total_size`` / ``sha256``（Computer 回显重算值）.

        Raises:
            BlobUploadError: 4019 各 reason（``busy`` / ``too_large`` 等；任何失败重试 = 新
                ``upload_id`` 从 0 重传，无断点续传）/ 空载荷 / 末块回显不符.
            BlobUploadUnsupportedError: 首块超时（目标疑为 0.4.0 前实现；``data`` 随异常保留）.
        """
        call = self._make_put_blob_call(computer, timeout)
        return await pump_blob(call, computer, data, name_hint=name_hint, chunk_size=chunk_size)

    def _make_put_blob_call(self, computer: str, timeout: int) -> Any:
        """构造 :func:`pump_blob` 的 ``call`` 适配器（绑定目标 Computer + 本 client 的 socketio）.

        Build a ``call`` adapter for :func:`pump_blob` bound to the target Computer + this
        client's socketio + namespace（与 :meth:`_make_blob_call` 同款适配器模式；pump 的 call
        签名不含 ``computer``，故在工厂处绑定）.
        """

        async def _call(
            upload_id: str | None,
            chunk_offset: int,
            eof: bool,
            chunk: bytes,
            declaration: Mapping[str, Any] | None,
        ) -> dict:
            req = self.create_put_blob_request(computer, upload_id, chunk_offset, eof, chunk, declaration)
            ack = await self.call(PUT_BLOB_EVENT, req, namespace=self._namespace, timeout=timeout)
            return cast(dict, ack)

        return _call

    async def _resolve_tool_call_binary_sideband(self, raw: Any, computer: str) -> Any:
        """扫描 ``CallToolResult`` 字典中 content items 的 ``_meta.a2c_blob_handle``，
        :func:`drain_blob` 还原全量字节并回填 ``data`` / ``blob``，清理 ``_meta.a2c_*``.

        Scan content items for ``_meta.a2c_blob_handle``; drain via :func:`drain_blob` and inject
        ``data`` / ``blob`` back; strip ``_meta.a2c_*`` keys so caller sees a normal inline result.

        协议依据 / Protocol: blob-transfer.md §5 + data-structures.md §BlobHandle.

        实现策略 / Strategy: 通过 :mod:`._blob_sideband` 纯函数收敛 async/sync 共享的结构变换，
        本方法只保留 ``await drain_blob`` 与错误兜底两处真正异步差异.
        Pure structural transforms live in ``_blob_sideband`` (#30 pattern); this method retains
        only the ``await drain_blob`` differentiator and the per-item error-tolerance shell.
        """
        call = self._make_blob_call()
        for item, meta, handle in _sb.extract_sideband_handles(raw):
            try:
                payload, _mime = await drain_blob(call, computer, handle)
            except Exception as e:  # noqa: BLE001 — 任何 drain 失败均原样保留 + 警告，避免吞噬整轮 tool_call
                logger.warning(
                    f"tool_call binary sideband drain failed for handle={handle!r}: {e}; keeping _meta.a2c_blob_handle intact",
                )
                continue
            _sb.inject_payload_into_content_item(item, meta, payload)
        return raw

    async def _on_skills_updated(self, data: dict) -> None:
        """处理 SKILL 集合更新通知（v0.2.1）：默认自动重拉 ``client:get_skills`` 并回调 ``on_skills_received``.

        Handle ``notify:update_skills``: default behavior re-fetches ``client:get_skills`` once and
        dispatches ``on_skills_received`` to the configured event handler (mirrors the existing
        ``notify:update_*`` auto-refresh pattern; hook errors are isolated and never propagated).
        """
        try:
            computer = data.get("computer")
            if not computer:
                logger.warning("UPDATE_SKILLS_NOTIFICATION missing 'computer'")
                return
            ret = await self.get_skills(computer)
            skills = ret.get("skills", [])
            logger.info(f"Skills refreshed from computer {computer}: count={len(skills)}")
            # v0.2.1: 派发 on_skills_received（hook 异常独立隔离，不污染拉取链路）
            # Dispatch on_skills_received; hook errors are isolated and never propagated.
            if self.event_handler and hasattr(self.event_handler, "on_skills_received"):
                try:
                    await self.event_handler.on_skills_received(computer, skills, self)
                except Exception as hook_exc:
                    logger.error(
                        f"on_skills_received hook raised for computer {computer}: {hook_exc}",
                        exc_info=True,
                    )
        except Exception as e:
            logger.error(f"Error handling skills updated notification: {e}", exc_info=True)

    async def get_computer_in_office(self, office_id: str, timeout: int = 20) -> SessionInfo | None:
        """
        异步获取指定房间内**唯一**的 Computer 信息（#230：「每 role 一席」，房内至多一台 Computer）
        Async get the single computer in the specified office (#230: one seat per role)

        换绑 Computer 由 ``notify:leave_office``（旧）→ ``notify:enter_office``（新）表达，无需遍历房内多台 Computer。

        Args:
            office_id (str): 房间ID / Office ID
            timeout (int): 超时时间 / Timeout duration

        Returns:
            SessionInfo | None: 房内的 Computer；房内暂无 Computer 时为 ``None`` / The computer, or ``None``

        Raises:
            SMCPProtocolError: 服务端以 flat ErrorPayload 拒绝（``400`` / ``4103`` / ``4104``）。
            ValueError: 响应 ``req_id`` 不匹配，或房内列出多于一台 Computer（服务端协议违规）。
        """
        agent_config = self.auth_provider.get_agent_config()
        req = ListRoomReq(
            agent=agent_config["agent"],
            req_id=f"list_computers_{agent_config['agent']}_{office_id}",
            office_id=office_id,
        )

        try:
            logger.debug(f"Getting computers in office {office_id}")
            response = await self.call(LIST_ROOM_EVENT, req, namespace=self._namespace, timeout=timeout)

            # flat ErrorPayload（#214：400 / 4103 无房 / 4104 跨房）→ 抛 SMCPProtocolError。
            # 必须**先于** req_id 校验：ErrorPayload 无 req_id，会被误报成「响应 req_id 不匹配」，
            # 把结构化拒绝伪装成协议违约。/ Must precede the req_id check: an ErrorPayload carries no
            # req_id and would otherwise surface as a misleading "mismatched req_id" ValueError.
            raise_for_error_payload(response)

            # 验证响应 / Validate response
            if response.get("req_id") != req["req_id"]:
                raise ValueError("Invalid response with mismatched req_id")

            # 房内唯一的 Computer（多于一台 ⇒ 服务端协议违规，抛错）/ The office's single Computer
            return _the_computer_in_office(response.get("sessions", []), office_id)

        except Exception as e:
            logger.error(f"Failed to get computer in office {office_id}: {e}", exc_info=True)
            raise

    async def get_computers_in_office(self, office_id: str, timeout: int = 20) -> list[SessionInfo]:
        """
        **已废弃**（#230）：改用 :meth:`get_computer_in_office`。房内至多一台 Computer，列表长度恒 ``<= 1``。
        **Deprecated** (#230): use :meth:`get_computer_in_office`; the list has at most one element.

        保留为过渡：委托 :meth:`get_computer_in_office` 并包装成列表，调用即发 ``DeprecationWarning``，将在后续版本移除。
        Kept as a shim delegating to :meth:`get_computer_in_office`; scheduled for removal.

        Args:
            office_id (str): 房间ID / Office ID
            timeout (int): 超时时间 / Timeout duration

        Returns:
            list[SessionInfo]: ``[computer]`` 或 ``[]`` / ``[computer]`` or ``[]``
        """
        warnings.warn(
            "get_computers_in_office() is deprecated since 0.5.0 (one computer per office); use get_computer_in_office()",
            DeprecationWarning,
            stacklevel=2,
        )
        computer = await self.get_computer_in_office(office_id, timeout=timeout)
        return [computer] if computer is not None else []
