# -*- coding: utf-8 -*-
"""展示安全出口（#310）/ Display-safe exits for Rich-markup sinks.

CLI 与输入选择器（``computer/inputs/cli_io.py``）都要把**不可信文本**放进 Rich 渲染通道：``console.print``
的 f-string、``Table`` 的标题与单元格、``Panel`` 正文。Rich 默认 ``markup=True``，文本里的 ``[/]`` 会抛
``MarkupError``（#295 审批门 P0 同族），而 ``repr()`` / ``str()`` **不提供任何保护**
（``console.print(repr("[/]"))`` 实测同样抛）。

本模块提供两个出口，二者都**不是**「可选 UI」依赖面的一部分：

- :func:`display_text` —— 任意不可信文本：清掉方向覆写 / 零宽（Cf、行分隔符），把其余控制字符转成
  ``\\xNN`` 可见形式（保留换行与制表符），最后中和 markup；
- :func:`display_exception` —— 异常回显：先 `exception_text` 脱敏（#289：pydantic ``input_value`` /
  git URL userinfo），再中和 markup。

放在 ``computer/utils/`` 而不是 ``cli/``：``cli.utils`` 会经 ``computer.computer`` 拉起重依赖，
``inputs/cli_io.py`` 反向 import 它构成循环；这里只依赖 ``utils.git_url``，rich 在调用时惰性导入
（纯 core 安装下 import 本模块不报错，与 #187/#226 的可选依赖契约一致）。
"""

from __future__ import annotations

import re
import unicodedata

from a2c_smcp.utils.diagnostics import exception_text
from a2c_smcp.utils.git_url import escape_unsafe_chars

#: 允许**原样保留**的空白：换行/制表符是多行描述与表格的正常排版，不是注入（保留它们才不会让
#: 常见的多行 tool description 变成 `line1\x0aline2`）。
_KEEP_WHITESPACE = frozenset("\n\t")

#: 直接替换为空格（而非转义）的字符类别：Cf（方向覆写 RLO / 零宽控制）+ Zl/Zp（行 / 段分隔符）。
#: 这些字符不可见却会伪造显示顺序，留着「可见化」也没有诊断价值。
#: 与 ``settings.schema.scrub_diagnostic_chars``（#293，Cc/Cs + 显式方向/行分隔**码位表**）**不是**
#: 同一判据：那边是诊断散文面（连 Cc 也变空格），本处保留 Cc 的可见转义、且覆盖**全部** Cf。
#: 两者共有的只是「不可见/方向字符要清掉」这条原则；码位表的单一权威收敛见 follow-up。
_SCRUB_CATEGORIES = frozenset({"Cf", "Zl", "Zp"})

_WHITESPACE_SPLIT = re.compile(r"([\n\t])")


def _scrub_spoofing_chars(text: str) -> str:
    """把方向覆写 / 零宽 / 行分隔符替换为空格 / Replace bidi & invisible format chars with spaces."""
    if not any(unicodedata.category(ch) in _SCRUB_CATEGORIES for ch in text):
        return text
    return "".join(" " if unicodedata.category(ch) in _SCRUB_CATEGORIES else ch for ch in text)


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


def display_width(value: object) -> int:
    """
    展示文本的**可见宽度**（不含 markup 转义引入的反斜杠）/ Visible width of a display value.

    ``display_text`` 会把 ``[`` 转成 ``\\[``（多一个反斜杠），但该反斜杠在终端上**不渲染**。按
    ``len(display_text(x))`` 对齐表格列时，值里方括号多的那几行会短一截；本函数给出真实可见宽度。
    """
    text = _scrub_spoofing_chars(str(value))
    return len(_escape_controls_keep_whitespace(text))


def display_exception(exc: BaseException) -> str:
    """
    异常回显的**展示安全出口**（#310）/ Safe exception text for display.

    :func:`~a2c_smcp.utils.diagnostics.exception_text` 负责脱敏（pydantic ``input_value`` / git URL
    userinfo / 路径 token 不外泄），但**不做** markup 转义，也**不处理 Cf 族**（方向覆写 / 零宽；它只经
    ``escape_unsafe_chars`` 处理 Cc/Cs）。故本函数补两步：:func:`_scrub_spoofing_chars` 清 Cf/Zl/Zp，
    :func:`rich.markup.escape` 中和 markup。

    函数自身绝不抛（错误回显若二次抛出会顶替原异常）。

    Args:
        exc: 待展示异常 / Exception to render.

    Returns:
        str: 可安全嵌入 Rich markup 的文本 / Markup-safe text.
    """
    from rich.markup import escape  # 惰性（同上）

    return escape(_scrub_spoofing_chars(exception_text(exc)))
