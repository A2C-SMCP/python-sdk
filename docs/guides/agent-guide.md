# Agent 使用指南

A2C-SMCP Agent 模块提供 Agent 端的 SMCP 协议客户端实现，支持同步和异步两种模式。

## 概述

Agent 模块主要包含：

- **认证系统**: 抽象认证接口和默认实现
- **客户端实现**: 同步和异步的 SMCP 协议客户端
- **事件处理**: 灵活的事件处理机制
- **类型定义**: 完整的类型系统支持

## 快速开始

### 同步客户端

```python
from a2c_smcp.agent import DefaultAgentAuthProvider, SMCPAgentClient

# 创建认证提供者
auth = DefaultAgentAuthProvider(
    agent_id="my_agent",
    office_id="my_office",
    api_key="your_api_key"
)

# 创建客户端并连接
client = SMCPAgentClient(auth_provider=auth)
client.connect_to_server("http://localhost:8000")

# 调用工具
result = client.emit_tool_call(
    computer="target_computer",
    tool_name="example_tool",
    params={"param1": "value1"},
    timeout=30
)

print(result)
```

### 异步客户端

```python
import asyncio
from a2c_smcp.agent import DefaultAgentAuthProvider, AsyncSMCPAgentClient

async def main():
    auth = DefaultAgentAuthProvider(
        agent_id="my_agent",
        office_id="my_office",
        api_key="your_api_key"
    )

    client = AsyncSMCPAgentClient(auth_provider=auth)
    await client.connect_to_server("http://localhost:8000")

    result = await client.emit_tool_call(
        computer="target_computer",
        tool_name="example_tool",
        params={"param1": "value1"},
        timeout=30
    )

    print(result)

asyncio.run(main())
```

## 认证系统

### 默认认证提供者

```python
from a2c_smcp.agent import DefaultAgentAuthProvider

auth = DefaultAgentAuthProvider(
    agent_id="my_agent",           # Agent 唯一标识
    office_id="my_office",         # 房间 ID
    api_key="your_api_key",        # 凭据：注入 Socket.IO 连接 auth dict 的 token 字段（#112 / AS-38）
    auth_field_name="token",       # auth dict 内凭据字段名（默认 token，可覆盖）
    extra_headers={                # 额外路由请求头（非鉴权；不再承载凭据）
        "User-Agent": "MyAgent/1.0"
    },
    auth_data={                    # 额外业务认证数据，与 api_key 合并进 auth dict
        "tenant_id": "t1"
    }
)
# 上述配置产生的连接 auth dict：{"tenant_id": "t1", "token": "your_api_key"}
# 连接面鉴权统一走 auth dict（HTTP header 不再参与鉴权）
```

### 自定义认证提供者

```python
from a2c_smcp.agent import AgentAuthProvider, AgentConfig

class MyAuthProvider(AgentAuthProvider):
    def __init__(self, agent_id: str, office_id: str, signer):
        self._agent_id = agent_id
        self._office_id = office_id
        self._signer = signer  # 任一能返回当前 token 的签发器（示例注入）

    def get_agent_id(self) -> str:
        return self._agent_id

    def get_connection_auth(self) -> dict | None:
        # 返回**当前可用**的凭据（带 TTL 的签发器在这里取新值）。
        # #112 起连接面鉴权只走 Socket.IO CONNECT 的 auth dict（字段名默认 ``token``），
        # **不要**再往 HTTP headers 放 ``Authorization``。
        return {"token": self._signer.current_token()}

    def get_connection_headers(self) -> dict[str, str]:
        # 仅**路由**类 header（与鉴权无关）。需要租户/链路标记时放这里。
        return {"X-Tenant-Id": "t1"}

    def get_agent_config(self) -> AgentConfig:
        return AgentConfig(
            agent=self._agent_id,
            office_id=self._office_id
        )
```

**provider 契约（#316）**：`get_connection_auth` / `get_connection_headers` 由 SDK 以 **bound method**
交给 python-socketio，在**每次连接尝试时**求值，因此必须返回**当前**凭据（token 过期后能拿到新值）：

| 方法 | 求值时机 |
|------|----------|
| `get_connection_headers` | 每次 `connect()` 调用起点 |
| `get_connection_auth` | 每次**成功建立 Engine.IO 连接**时（namespace CONNECT 之前）；未建链的尝试不调用 |

实现要求：

- **必须自带缓存 / 刷新 / 超时**：该方法会在自动重连循环里被反复调用（间隔由 `reconnection_delay` 控制）；
  不要在调用内做无界阻塞（如同步网络取 token 无超时），也不要每次全新签发造成抖动。
- **注意调用线程 / 事件循环**：**sync** 客户端的首连在宿主调用线程上求值，**自动重连在 socketio 的重连后台线程**
  上求值；**async** 客户端恒在事件循环内。provider 内的可变状态（token 缓存 / `requests.Session` /
  线程亲和的签发器）必须线程安全（或按线程隔离）。
- **异常语义（按方法 / 路径不同）**：
  - `get_connection_headers` 在每次 `connect()` 起点求值：**首连**时其异常原样冒出（SDK 不包装）；
    **自动重连循环内**，SDK 只把**传输层异常族**（`ConnectionError` / `TimeoutError`，以及 `httpx` /
    `httpcore` / `requests` / `urllib3` / `aiohttp` 模块内的异常）规整为 socketio `ConnectionError`，让循环
    按 `reconnection_attempts` / 退避继续重试（缺省 0 = 不限次数）；其余异常原样逃出、不被吞——裸 `OSError`
    的其它子类（`FileNotFoundError` / `PermissionError` 等本地错误，重试不会自愈；以及裸 `ssl.SSLError` /
    `socket.gaierror` 这类 DNS/TLS 错误，通常已被 requests/httpx 包装）与 `TypeError` 等编程错误同样逃出
    （例外：`RuntimeError` 属既有握手异常族，循环内仍按 Y10 契约规整；`ValueError` 由上游循环自行吞掉后
    重试）。一次瞬时传输失败不会终结自愈，bug 也不会被静默重试掩盖。
  - `get_connection_auth` 在上游 Engine.IO 建链处理器内求值，异常**不经过 SDK**：当前依赖下限
    （python-engineio>=4.14 / python-socketio>=5.17，v0.5.2 起）把处理器异常包装重抛为
    `ConnectionError('Connect handler failed: ...')`（仍是 socketio `ConnectionError`，重连循环按可重试处理）；
    更旧的上游（engineio 4.12.x）会吞掉异常、表现为约 1 秒后的通用 `ConnectionError`。
    两种形态都只废掉**当次尝试**，下一次重试会重新求值。
  - 异常消息中**不得内嵌 token / secret**（可能进日志）。
- **不得回调 client**：provider 不得调用同一个 `SMCPAgentClient` / `AsyncSMCPAgentClient` 的任何连接/事件方法
  （会与 socketio 连接循环重入）。
- **显式覆盖的静态值不会刷新**：调用 `connect_to_server(url, auth=..., headers=...)` 时，显式参数**优先**于
  provider 且 provider 对应方法**不会被调用**（`auth=None` 表示本次连接不带 auth dict）；但显式传入的是
  **一次性静态值**，socketio 会缓存它并在之后每次自动重连**原样复用**——轮换凭据请走 provider（callable），
  否则等同重新引入 #316。

## 事件处理

### 同步事件处理器

```python
from a2c_smcp.agent.types import AgentEventHandler
from a2c_smcp.smcp import (
    EnterOfficeNotification,
    LeaveOfficeNotification,
    UpdateMCPConfigNotification,
    SMCPTool
)

class MyEventHandler:
    def on_computer_enter_office(
        self,
        data: EnterOfficeNotification,
        client: SMCPAgentClient
    ) -> None:
        print(f"Computer {data['computer']} joined")
        # 自动获取工具列表
        tools = client.get_tools_from_computer(data['computer'], timeout=10)
        print(f"Got {len(tools['tools'])} tools")

    def on_computer_leave_office(
        self,
        data: LeaveOfficeNotification,
        client: SMCPAgentClient
    ) -> None:
        print(f"Computer {data['computer']} left")

    def on_computer_update_config(
        self,
        data: UpdateMCPConfigNotification,
        client: SMCPAgentClient
    ) -> None:
        print(f"Computer {data['computer']} updated config")

    def on_tools_received(
        self,
        computer: str,
        tools: list[SMCPTool],
        client: SMCPAgentClient
    ) -> None:
        print(f"Received {len(tools)} tools from {computer}")

# 使用
handler = MyEventHandler()
client = SMCPAgentClient(auth_provider=auth, event_handler=handler)
```

### 异步事件处理器

```python
from a2c_smcp.agent.types import AsyncAgentEventHandler

class MyAsyncEventHandler:
    async def on_computer_enter_office(
        self,
        data: EnterOfficeNotification,
        client: AsyncSMCPAgentClient
    ) -> None:
        await self.handle_new_computer(data['computer'])

    async def on_computer_leave_office(
        self,
        data: LeaveOfficeNotification,
        client: AsyncSMCPAgentClient
    ) -> None:
        await self.cleanup_computer(data['computer'])

    async def on_computer_update_config(
        self,
        data: UpdateMCPConfigNotification,
        client: AsyncSMCPAgentClient
    ) -> None:
        await self.refresh_config(data['computer'])

    async def on_tools_received(
        self,
        computer: str,
        tools: list[SMCPTool],
        client: AsyncSMCPAgentClient
    ) -> None:
        await self.register_tools(computer, tools)
```

## 工具调用

### 基本调用

```python
from mcp.types import CallToolResult

# 同步调用
result: CallToolResult = client.emit_tool_call(
    computer="target_computer",
    tool_name="file_read",
    params={"path": "/path/to/file.txt"},
    timeout=30
)

if result.isError:
    print(f"Error: {result.content}")
else:
    print(f"Success: {result.content}")

# 异步调用
result = await async_client.emit_tool_call(
    computer="target_computer",
    tool_name="file_read",
    params={"path": "/path/to/file.txt"},
    timeout=30
)
```

### 获取工具列表

```python
# 同步
tools = client.get_tools_from_computer("target_computer", timeout=20)
for tool in tools['tools']:
    print(f"- {tool['name']}: {tool['description']}")

# 异步
tools = await async_client.get_tools_from_computer("target_computer", timeout=20)
```

### 获取桌面信息

```python
# 同步
desktop = client.get_desktop_from_computer(
    "target_computer",
    size=10,                           # 限制窗口数量
    window="window://specific_window", # 指定窗口（可选）
    timeout=20
)
print(f"Desktop windows: {len(desktop['desktops'])}")

# 异步
desktop = await async_client.get_desktop_from_computer(
    "target_computer",
    size=10,
    timeout=20
)
```

### 获取房间内的 Computer

v0.5.0 起房间是「**每 role 一席**」（protocol#66）：一房至多 1 Agent、至多 1 Computer，即一个 Agent
同一时刻至多连一台 Computer。房内**唯一**的 Computer 用 `get_computer_in_office` 获取：

```python
from a2c_smcp.smcp import SessionInfo

# 同步
computer: SessionInfo | None = client.get_computer_in_office("my_office", timeout=20)
if computer is not None:
    print(f"Computer: {computer['name']} (sid: {computer['sid']})")

# 异步
computer = await async_client.get_computer_in_office("my_office", timeout=20)
```

- 房内暂无 Computer ⇒ `None`；服务端列出多于一台 ⇒ 视为服务端协议违规，抛 `ValueError`（不替你挑一台）。
- **换绑 Computer** 不引入新事件：旧 Computer 离房（`notify:leave_office`）→ 新 Computer 入房
  （`notify:enter_office`）。收到 leave 清理旧 Computer 的工具 / Desktop / SKILL 缓存，收到 enter 重新拉取。
- `get_computers_in_office`（返回列表）**已废弃**：仍可用（委托 `get_computer_in_office`，返回 `[c]` / `[]`），
  调用即发 `DeprecationWarning`，将在后续版本移除。

## 房间管理

### 加入房间

```python
# 同步
client.join_office("my_office", "my_agent")

# 异步
await async_client.join_office("my_office", "my_agent")
```

> **本调用等待服务端裁决（自 #218 起）。** `server:join_office` 有 ack 通道（成功空 ack / 失败 flat
> `ErrorPayload`），Agent 客户端现在**读取**该 ack：入房被拒会抛
> `SMCPProtocolError`，`.code` 可机器分流（见下方「入房失败的处理」）。等待是**有界**的
> （`OFFICE_JOIN_TIMEOUT` = 10 秒）；同步侧还要叠加 office 操作锁的等待（前方有在途 office 操作时，
> 典型最坏约 2×10 秒，多个排队者时更长）——调用方在事件回调内调用会阻塞该回调线程。
>
> **取锁期间被抢占 ⇒ 本调用静默返回、不发包**（返回形如成功，不抛）。触发者是更新的声明（并发
> `leave_office` / 换房）或会话边界（断连/重连钩子）：前者由后到者负责，后者在「传输中断且会自动
> 重连」时保留意图交给重放，在手工断开 / 服务端踢出时意图已清空、不会再有重放。需要确认是否真的在
> 房里时，以服务端事实为准。
>
> **身份在一条连接内不可变。** 协议规定：同一 sid 声明与既有会话不同的 `role` / `name` ⇒ 拒绝（`403`）。
> 因此**同一条连接**上不能用不同的 `agent_name` 再次 `join_office`——服务端会以 `403` 拒绝。
> 只要本端仍记得已确认的会话身份，异常文案就会附带「本连接会话身份已固化为 `<name>`；改名须重新建立
> 连接」提示；**先 `leave_office` 再改名不会**出现该提示（退房会作废本地身份记忆），此时按同一条规则
> 处理：换名须**重新建立连接**（新 sid）后再入房。换房（不同 `office_id`）不受影响，但 Agent **必须**
> 先 `leave_office` 再入新房（见下文）。

### 入房失败的处理

```python
from a2c_smcp.agent.errors import SMCPProtocolError

try:
    await async_client.join_office("my_office", "my_agent")
except SMCPProtocolError as e:
    # e.code: 4101 房内已有 Agent（本 role 席位已占）/ 4106 已在其它房 / 403 改名被拒 / 400 载荷畸形
    #         按 e.code 分流即可：Agent 自己发起的入房，被占席位恒为 agent（入房异常不携带服务端 details）
    #         -1 = 服务端拒绝但码不可解析（未获裁决）
    print(f"入房被拒：{e.code} {e.error_message}")  # str(e) 形如 "[4101] Room already has an agent"
```

失败后的**本地状态**遵守一条统一规则（显式入房与自动回房同规则、同文案）：

- **明确拒绝**：入房意图回退到「最近一次被服务端确认过的房间」——已经在一个房里换房被拒时，不会
  连带丢掉原房的自动回房能力；
- **未获裁决 / 传输层失败**（超时、连接已断）：意图与「已确认房」一并清空，**不臆断**服务端状态。

> 上述效应**只在本次声明仍是最新时施加**：若同拍已被断连 / 重连的会话边界抢先（超时前连接已断，
> 钩子推进了 generation），意图**保留**待重连重放——重放会用同一张表重新裁决，成功即恢复、被拒才清空。

超时不是 builtin 异常：`socketio.exceptions.TimeoutError` **不是** `TimeoutError` 的子类，按
`a2c_smcp.agent.OFFICE_ACK_TIMEOUT_ERRORS` 捕获（亦可从 `a2c_smcp.agent.base` 导入）；未连接就调用则抛
`socketio.exceptions.BadNamespaceError`（发送前失败，**不保留**意图，请先连接）。

**超时（`未获裁决`）后如何收敛**：服务端可能其实已把你加入房间。协议支持的恢复手段是**重发同一次
入房**——同会话重复加入同一房间会被服务端幂等放行（成功 = 空 ack）；要换房则必须先 `leave_office`，
否则会被 `4106` 拒绝。

### 自动回房：瞬态冲突的有界退避重试（#212）

传输层断线自动重连后，SDK 会重放同一份入房意图（`_desired_office`）。若服务端**尚未回收**本客户端的
旧会话（静默断线时它要等自身心跳超时，socket.io 默认最长 **45 秒**），重放会被判 `4101`（旧会话仍占着
本 role 的席位）——协议把这种成因定义为**瞬态冲突**，只允许在**重连恢复路径**上有界重试。`4105` 自
protocol#66 起是**预留码**（服务端不得产出），收到即按对端协议违规记录、**不重试**。

- 默认按 `1→2→4→5→5…` 秒退避重试，**预算 45 秒**（= socket.io 默认最长回收窗口）；预算耗尽才落失败
  效应与错误日志 ⇒ 网络抖动通常**无感自愈**，无需手工重入。
- **可配置**：`client.office_rejoin_retry_budget = 30.0`（`AsyncSMCPAgentClient` / `SMCPAgentClient`
  的公开实例属性；`<= 0` 关掉重试，退化为单次尝试）。部署方调大了服务端 `ping_interval` /
  `ping_timeout` 时须相应调大——协议的 SHOULD 级部署约束（回收窗口应与客户端可接受的恢复时延相称）
  是补偿能生效的前提。
- **只给回放路径**：显式 `join_office` 不重试（首次入房撞上冲突即永久冲突）；`4105` / `4106` / `500` / 未知码 /
  无码 / 传输层失败也不重试。退避期间 office 操作锁是空闲的（每次尝试各取一次），恢复耗时上界 =
  预算 + 一次有界 ACK 等待。
- **重启不在重试范围之内**：退避重试只作用于**回放路径**（前提是一次「传输中断后意图被保留」的会话）。
  进程被杀后重启是**新进程**，走的是**显式** `join_office`：撞上上一进程尚未回收的旧会话（仍占着席位）
  ⇒ `4101`，会**直接抛** `SMCPProtocolError`（不重试）。此时只能等旧会话被回收后由调用方自己重试——
  **改名无效**（席位与名字无关）。Computer 侧有对等通道（预置 `office_id` 再 `connect()` 即走
  重放路径，见 computer-guide），Agent 侧没有。

### 离开房间

```python
# 同步
client.leave_office("my_office")

# 异步
await async_client.leave_office("my_office")
```

`leave_office` **等服务端 ACK**（协议 `server:leave_office` 有 ack：成功 = 空、失败 = flat `ErrorPayload`），
有界 10 秒（`OFFICE_JOIN_TIMEOUT`）。本地入房意图与已确认房号**先于发包**清掉，无论结果如何；服务端拒绝
（`400` / `500`）抛 `SMCPProtocolError`，超时按 `OFFICE_ACK_TIMEOUT_ERRORS` 捕获。换房请等 `leave_office`
返回后再 `join_office`——只发不等时，紧随其后的 join 可能在服务端先落地而被判 `4106`。

`join_office` / `leave_office` 的 `namespace` 参数可省略，缺省为客户端构造时的命名空间（默认 `/smcp`）。

**断开连接**：`disconnect()` 在自动重连窗口内同样生效——清空入房意图并**中止**重连（此前 socketio 的
`disconnect()` 在该窗口内什么都不做，重连成功后会自动回到旧房）。自动重连撞上 `4008`（协议版本不兼容）
时，客户端停止重连、记 ERROR 并清空意图，不再无限重试。

## 错误处理

### 连接错误

```python
try:
    client.connect_to_server("http://localhost:8000")
except Exception as e:
    print(f"Connection failed: {e}")
```

### 工具调用错误

```python
try:
    result = client.emit_tool_call(
        computer="target_computer",
        tool_name="risky_tool",
        params={},
        timeout=10
    )

    if result.isError:
        print(f"Tool error: {result.content}")
    else:
        print(f"Success: {result.content}")

except TimeoutError:
    print("Tool call timed out")
except Exception as e:
    print(f"Unexpected error: {e}")
```

### 重试机制

```python
import time
from typing import Optional

def retry_tool_call(
    client: SMCPAgentClient,
    computer: str,
    tool_name: str,
    params: dict,
    max_retries: int = 3,
    timeout: int = 30
) -> Optional[CallToolResult]:
    for attempt in range(max_retries):
        try:
            result = client.emit_tool_call(
                computer, tool_name, params, timeout
            )
            if not result.isError:
                return result
        except Exception as e:
            print(f"Attempt {attempt + 1} failed: {e}")

        if attempt < max_retries - 1:
            time.sleep(2 ** attempt)  # 指数退避

    return None
```

## 资源管理

### 同步客户端

```python
try:
    client = SMCPAgentClient(auth_provider=auth)
    client.connect_to_server("http://localhost:8000")

    # 业务逻辑
    result = client.emit_tool_call(...)

finally:
    if client.connected:
        client.disconnect()
```

### 异步客户端（上下文管理器）

```python
async with AsyncSMCPAgentClient(auth_provider=auth) as client:
    await client.connect_to_server("http://localhost:8000")

    # 业务逻辑
    result = await client.emit_tool_call(...)

    # 自动断开连接
```

## 配置选项

### 连接配置

```python
# 同步
client.connect_to_server(
    url="http://localhost:8000",
    namespace="/smcp",
    transports=["websocket"],
    wait_timeout=10
)

# 异步
await async_client.connect_to_server(
    url="http://localhost:8000",
    namespace="/smcp",
    transports=["websocket"],
    wait_timeout=10
)
```

## 调试

```python
import logging

# 启用详细日志
logging.basicConfig(level=logging.DEBUG)

# 检查连接状态
if client.connected:
    print("Connected")
else:
    print("Not connected")

# 监听所有事件（调试用）
@client.on('*')
def catch_all(event, *args):
    print(f"Event: {event}, args: {args}")
```

## 常见问题

1. **连接失败**
   - 检查服务器 URL 是否正确
   - 验证网络连接
   - 确认认证信息有效

2. **工具调用超时**
   - 增加超时时间
   - 检查目标 Computer 是否在线
   - 验证工具名称和参数

3. **事件处理器未被调用**
   - 确认事件处理器已正确注册
   - 检查房间 ID 是否匹配
   - 验证 Socket.IO 连接状态

## 参考

- 协议事件: [事件规范](https://github.com/A2C-SMCP/a2c-smcp-protocol/blob/main/specification/events.md)
- 数据结构: [数据结构规范](https://github.com/A2C-SMCP/a2c-smcp-protocol/blob/main/specification/data-structures.md)
