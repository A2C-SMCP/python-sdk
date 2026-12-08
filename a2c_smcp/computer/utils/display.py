# -*- coding: utf-8 -*-
"""展示安全出口（#310）/ Display-safe exits for Rich-markup sinks.

CLI 与输入选择器（``computer/inputs/cli_io.py``）都要把**不可信文本**放进 Rich 渲染通道：``console.print``
的 f-string、``Table`` 的标题与单元格、``Panel`` 正文。Rich 默认 ``markup=True``，文本里的 ``[/]`` 会抛
``MarkupError``（#295 审批门 P0 同族），而 ``repr()`` / ``str()`` **不提供任何保护**
（``console.print(repr("[/]"))`` 实测同样抛）。

本模块提供三个出口，都**不是**「可选 UI」依赖面的一部分：

- :func:`display_text` —— 任意不可信文本：清掉方向覆写 / 零宽（Cf、行分隔符），把其余控制字符转成
  ``\\xNN`` 可见形式（保留换行与制表符），最后中和 markup；
- :func:`display_exception` —— 异常回显：先 `exception_text` 脱敏（#289：pydantic ``input_value`` /
  git URL userinfo / ``loc`` 段凭据；#322），再中和 markup；
- :func:`display_repr` —— ``repr`` 的单一出口：先 ``repr`` 再走 :func:`display_text`，杜绝
  ``escape(x)!r`` / ``repr(escape(x))`` 这类「转义后再 repr」的顺序缺陷（#310 真缺陷形态，#322 收口）。

放在 ``computer/utils/`` 而不是 ``cli/``：``cli.utils`` 会经 ``computer.computer`` 拉起重依赖，
``inputs/cli_io.py`` 反向 import 它构成循环；这里只依赖 ``a2c_smcp.utils`` 层（git_url / diagnostics /
display_chars），rich 在调用时惰性导入（纯 core 安装下 import 本模块不报错，与 #187/#226 的可选依赖
契约一致）。
"""

from __future__ import annotations

import re

from a2c_smcp.utils.diagnostics import exception_text

#: 方向覆写 / 零宽 / 行分隔符的判据已收口到 :mod:`a2c_smcp.utils.display_chars`（#322）：与 settings
#: 诊断面共享显式码位表；本别名保留原函数名（单出口函数体锁与变异矩阵匹配 `_scrub_spoofing_chars(...)`）。
from a2c_smcp.utils.display_chars import scrub_spoofing_chars as _scrub_spoofing_chars
from a2c_smcp.utils.git_url import escape_unsafe_chars

#: 允许**原样保留**的空白：换行/制表符是多行描述与表格的正常排版，不是注入（保留它们才不会让
#: 常见的多行 tool description 变成 `line1\x0aline2`）。
_KEEP_WHITESPACE = frozenset("\n\t")

_WHITESPACE_SPLIT = re.compile(r"([\n\t])")


def _escape_controls_keep_whitespace(text: str) -> str:
    """控制字符 → ``\\xNN`` 可见形式，但放行换行 / 制表符 / Escape control chars, keep newline/tab."""
    return "".join(
        segment if segment in _KEEP_WHITESPACE else escape_unsafe_chars(segment)
        for segment in _WHITESPACE_SPLIT.split(text)
    )


def display_text(value: object) -> str:
    """
    不可信文本的**展示安全出口**（#310）/ Safe display text for Rich-markup sinks.

    三层处理，缺一不可：

    1. Cf / Zl / Zp → 空格：``safe\\u202eevil`` 之类会让终端把后半行倒序显示（#293 同族）；
    2. 其余 Cc / Cs → ``\\xNN`` 可见形式：ESC 序列不会真的驱动终端，但排障时仍看得出「这里有个控制字符」；
    3. :func:`rich.markup.escape`：中和 ``[/]`` / ``[red]`` 等标记。

    ``repr()`` / ``str()`` **不构成安全出口**，必须经过本函数。

    Args:
        value: 任意待展示值（会先 ``str()``）。/ Any value; stringified first.

    Returns:
        str: 可安全嵌入 Rich markup 的文本 / Markup-safe text.
    """
    from rich.markup import escape  # 惰性：纯 core 安装下 import 本模块不应拉 rich（#226）

    text = _scrub_spoofing_chars(str(value))
    return escape(_escape_controls_keep_whitespace(text))


def display_repr(value: object) -> str:
    """
    ``repr(value)`` 的**展示安全出口**（#322）/ Safe display form of ``repr(value)``.

    等价于 ``display_text(repr(value))``：**repr 先于 markup 转义**。调用方不要写成
    ``f"{x!r}"`` / ``f"{escape(x)!r}"``——后者的 ``repr`` 在 ``escape`` 之后执行（或绕过出口），
    会把方括号重新裸露，正是 #310 实测的 ``MarkupError`` 缺陷形态。

    与既有 ``escape(repr(x))`` 对普通值逐字一致（repr 的引号 / 转义保留）；自定义 ``__repr__`` 返回的
    原始 Cc/Cf 也会被可见化 / 清空。rich 仍是惰性导入（delegate 到 :func:`display_text`）。

    Args:
        value: 任意待展示值 / Any value.

    Returns:
        str: 可安全嵌入 Rich markup 的 repr 文本 / Markup-safe repr text.
    """
    return display_text(repr(value))


def display_width(value: object) -> int:
    """
    ``display_text(value)`` **渲染后**占用的终端 cell 宽度 / Visible width after Rich markup parsing.

    以 Rich 自己的 markup 解析结果为准，而不是 ``len()`` 近似：宽字符（CJK / 全角）算 2、组合字符算 0、
    ``\\[`` 的反斜杠被还原、尾随反斜杠按 Rich 规则计宽、控制字符按 ``\\xNN`` 可见形式计宽、Cf/Zl/Zp 按
    空格计宽（#322）。

    限制（调用方需知）：

    - **制表符**是位置相关的（``rich.cells.cell_len`` 记 0），本函数只服务**单行**表格列对齐；
    - 多行文本没有单一宽度；
    - 当前生产调用点只有 REPL 候选列的 ASCII ``bundle_id``，这些限制不影响现状。

    rich 在调用时惰性导入（纯 core 安装下 import 本模块不报错，与 #187/#226 的可选依赖契约一致）。
    """
    from rich.cells import cell_len
    from rich.text import Text

    return cell_len(Text.from_markup(display_text(value)).plain)


def display_exception(exc: BaseException) -> str:
    """
    异常回显的**展示安全出口**（#310）/ Safe exception text for display.

    :func:`~a2c_smcp.utils.diagnostics.exception_text` 负责脱敏（pydantic ``input_value`` / git URL
    userinfo / ``loc`` 段凭据 / 路径 token 不外泄）**并**在 #322 起于单一返回处清 Cf/Zl/Zp，但**不做**
    markup 转义。故本函数补 :func:`rich.markup.escape` 中和 markup；:func:`_scrub_spoofing_chars` 保留为
    幂等防线（`exception_text` 未来退化时展示路径仍安全，单出口函数体锁也依赖此调用）。

    函数自身绝不抛（错误回显若二次抛出会顶替原异常）。

    Args:
        exc: 待展示异常 / Exception to render.

    Returns:
        str: 可安全嵌入 Rich markup 的文本 / Markup-safe text.
    """
    from rich.markup import escape  # 惰性（同上）

    return escape(_scrub_spoofing_chars(exception_text(exc)))
