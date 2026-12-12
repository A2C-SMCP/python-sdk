"""
文件名: cli_io.py
作者: JQQ
创建日期: 2025/9/18
最后修改日期: 2025/9/18
版权: 2023 JQQ. All rights reserved.
依赖: 可选依赖（``a2c-smcp[cli]`` extra）: prompt_toolkit, rich —— 惰性导入（#226）
描述:
  中文: 命令行交互 I/O 抽象，提供异步的提示输入、密码输入、选项选择与命令执行封装。
  English: CLI interactive I/O abstraction. Provides async prompt input, password input,
           pick options and command execution wrappers.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from a2c_smcp.computer.mcp_clients.model import PickStringOption
from a2c_smcp.computer.utils import console as console_util
from a2c_smcp.computer.utils.display import display_text
from a2c_smcp.computer.utils.optional_deps import require_cli_dependency

if TYPE_CHECKING:
    from prompt_toolkit import PromptSession
else:

    def PromptSession(*args: Any, **kwargs: Any) -> Any:
        """中文: 惰性 shim（#226）——调用时才导入 prompt_toolkit；缺依赖抛可行动 ImportError。

        English: Lazy shim (#226): imports prompt_toolkit at call time and raises an actionable
        ImportError when the ``[cli]`` extra is missing. Kept under the real name because tests
        monkeypatch ``cli_io.PromptSession``.
        """
        return require_cli_dependency("prompt_toolkit").PromptSession(*args, **kwargs)


async def ainput_prompt(
    message: str,
    *,
    password: bool = False,
    default: str | None = None,
    session: PromptSession | None = None,
) -> str:
    """
    中文: 提示用户输入字符串；当 password=True 时进行掩码输入。
    English: Prompt user for a string input; when password=True, mask the input.
    """
    sess = session or PromptSession()
    prompt_text = f"{message} " + (f"[default: {repr(default)}] " if default is not None else "")
    # 中文: 若未提供 session，说明在交互循环外部调用，为避免与 a2c> 冲突，强制换行并启用 raw。
    # English: If no session provided (outside interactive loop), start on a new line and enable raw to avoid conflicts.
    value: str
    if session is None:
        prompt_text = "\n" + prompt_text
        patch_stdout = require_cli_dependency("prompt_toolkit.patch_stdout").patch_stdout
        with patch_stdout(raw=True):
            try:
                value = str(await sess.prompt_async(prompt_text, is_password=password))
            except (EOFError, KeyboardInterrupt):
                return default or ""
    else:
        # 中文: 复用交互循环的 session，不额外换行；由外层 prompt_toolkit 负责正确重绘与光标管理。
        # English: Reuse interactive loop session; no extra newline; rely on outer prompt_toolkit for redraw/cursor.
        try:
            value = str(await sess.prompt_async(prompt_text, is_password=password))
        except (EOFError, KeyboardInterrupt):
            return default or ""
    if value == "" and default is not None:
        return default
    return value


async def ainput_pick(
    message: str,
    options: Sequence[str | PickStringOption],
    *,
    default_index: int | None = None,
    multi: bool = False,
    session: PromptSession | None = None,
) -> None | str | PickStringOption | list[Any]:
    """
    中文: 让用户以序号选择一个或多个条目。支持 ``str`` 与 ``PickStringOption`` 两种条目
          （#192：PickStringOption 表格展示 ``label``、**返回条目本身**——label 允许重复，
          按条目返回才可无歧义映射 value）。str 入参 → str 返回（向后兼容）。
    English: Let user pick one or multiple items by index. ``PickStringOption`` items display their
             ``label`` and are returned as-is (labels may duplicate); ``str`` in → ``str`` out.
    """
    if not options:
        return [] if multi else ""

    Table = require_cli_dependency("rich.table").Table  # noqa: N806 - 保持与 rich 同名，AST 守卫据此识别
    # `message` 由调用方按 input 定义拼出（``.tfrobot/mcp.json`` / plugin 声明面，可随仓库分发），
    # 标签同样来自声明面——两者都可能含 ``[/]``，未转义时 rich 直接抛 MarkupError（#310）。
    table = Table(title=display_text(message))
    table.add_column("#", justify="right")
    table.add_column("Option", overflow="fold")
    for idx, opt in enumerate(options):
        table.add_row(display_text(idx), display_text(opt.label if isinstance(opt, PickStringOption) else opt))
    console_util.console.print(table)  # markup-safe: 单元格已逐格过 display_text；table 是 Table 对象

    tip = "输入序号，多个用逗号分隔" if multi else "输入序号"
    if default_index is not None and 0 <= default_index < len(options):
        tip += f"（默认: {default_index}）"

    sess = session or PromptSession()
    while True:
        try:
            raw = await sess.prompt_async(f"{tip}: ")
        except (EOFError, KeyboardInterrupt):
            # #192 / §5.12：default 回退语义**上移至调用方**（resolver 层独占决策——EOF 视为「无用户值」，
            # 由调用方回退 default / 首项且**不反向持久化**）。本函数为纯选择原语：EOF → ""。
            return [] if multi else ""

        raw = raw.strip()
        if raw == "":
            # 空输入同上：结束选择、回退交给调用方（若调用方需接受默认，须自判——resolver 走 §5.12 解析链）。
            return [] if multi else ""

        try:
            if multi:
                idxs = [int(x.strip()) for x in raw.split(",") if x.strip() != ""]
                if any(i < 0 or i >= len(options) for i in idxs):
                    console_util.console.print("[yellow]序号越界，请重试 / Index out of range, please retry[/yellow]")
                    continue
                picked = [options[i] for i in idxs]
                # 去重保持顺序
                seen: set[Any] = set()
                result: list[Any] = []
                for p in picked:
                    if p not in seen:
                        seen.add(p)
                        result.append(p)
                return result
            else:
                idx = int(raw)
                if idx < 0 or idx >= len(options):
                    console_util.console.print("[yellow]序号越界，请重试 / Index out of range, please retry[/yellow]")
                    continue
                return options[idx]
        except ValueError:
            console_util.console.print("[yellow]请输入有效的数字 / Please enter valid number(s)[/yellow]")


async def arun_command(
    command: str,
    *,
    cwd: str | None = None,
    timeout: float | None = None,
    shell: bool = True,
    parse: str = "raw",
) -> Any:
    """
    中文: 异步执行命令并返回结果，支持超时、工作目录与解析模式。
    English: Run a command asynchronously with timeout, cwd, and parse modes.
    parse: 'raw' | 'lines' | 'json'
    """
    if shell:
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    else:
        # 简化处理：当 shell=False 时仅将 command 作为可执行名，不拆分参数
        proc = await asyncio.create_subprocess_exec(
            command,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    try:
        if timeout:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
        else:
            stdout, stderr = await proc.communicate()
    except TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        raise TimeoutError(f"Command timeout: {command}") from None

    rc = proc.returncode
    out = stdout.decode(errors="ignore") if stdout else ""
    err = stderr.decode(errors="ignore") if stderr else ""
    if rc != 0:
        # 保留原始输出，交由上层决定是否继续
        raise RuntimeError(f"Command failed (rc={rc}): {command}\nSTDERR: {err.strip()}")

    out = out.strip()
    if parse == "lines":
        return [line for line in out.splitlines() if line.strip() != ""]
    if parse == "json":
        import json

        try:
            return json.loads(out)
        except Exception:
            # 回退为原始文本
            return out
    return out
