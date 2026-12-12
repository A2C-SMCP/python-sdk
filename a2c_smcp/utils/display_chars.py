# -*- coding: utf-8 -*-
"""不可见 / 方向覆写字符判据的**单一源**（#322，收口 #293/#310 的两份实现）/
Single source for invisible & bidi-control character criteria.

仓库里有**两套刻意不同**的判据，共享「哪些方向/行分隔码位必须清掉」这份显式码位表与替换原语：

- :func:`scrub_diagnostic_chars`（settings 诊断面，镜像 rust ``scrub_diagnostic_chars``）：
  ``Cc``/``Cs`` + 显式方向/行分隔码位表 → 空格。诊断散文（校验 reason / 市场名 / 路径）里 Cc 变空格
  才不会被当成换行或日志行伪造。
- :func:`scrub_spoofing_chars`（CLI 展示面，#310）：**全部** ``Cf`` + ``Zl``/``Zp`` → 空格；``Cc``/``Cs``
  **不**在此处理（展示出口 :func:`a2c_smcp.computer.utils.display.display_text` 把它们转成 ``\\xNN``
  可见形式，保留排障价值）。

两者的关系由 ``tests/unit_tests/utils/test_display_chars.py`` 对拍锁定：显式码位表必须是展示面类别集的
子集；``Cc`` 与显式表之外的 ``Cf``（如 U+00AD）在两套判据下**故意**不同。合并两套语义会改变已发布行为
（诊断面会开始清 U+00AD；展示面会把 ESC 变成空格），本模块只收口共享部分。
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable

#: 展示面判据：整类 Cf（方向覆写 / 零宽）+ Zl/Zp（行 / 段分隔）→ 空格。
SPOOFING_CATEGORIES: frozenset[str] = frozenset({"Cf", "Zl", "Zp"})

#: 诊断面判据：Cc（控制字符）+ Cs（孤立代理项）→ 空格。
DIAGNOSTIC_UNSAFE_CATEGORIES: frozenset[str] = frozenset({"Cc", "Cs"})

#: 诊断面显式码位表（镜像 rust ``is_unsafe_display_char``）：U+061C ALM、U+200B–U+200F、
#: U+2028–U+202E、U+2060–U+206F、U+FEFF。除连续 range 里的未分配保留槽 U+2065（Cn）外，全部落在
#: 展示面的 ``Cf``/``Zl``/``Zp`` 类别集内（对拍锁定）。
DIAGNOSTIC_UNSAFE_RANGES: tuple[tuple[int, int], ...] = (
    (0x061C, 0x061C),
    (0x200B, 0x200F),
    (0x2028, 0x202E),
    (0x2060, 0x206F),
    (0xFEFF, 0xFEFF),
)


def is_spoofing_char(ch: str) -> bool:
    """字符是否属于展示面要清掉的不可见 / 方向字符（整类 Cf + Zl/Zp）。"""
    return unicodedata.category(ch) in SPOOFING_CATEGORIES


def is_diagnostic_unsafe_char(ch: str) -> bool:
    """字符是否会在终端 / 日志行里伪造视觉（控制、代理项、显式方向/行分隔码位）。"""
    if unicodedata.category(ch) in DIAGNOSTIC_UNSAFE_CATEGORIES:
        return True
    code = ord(ch)
    return any(low <= code <= high for low, high in DIAGNOSTIC_UNSAFE_RANGES)


def replace_with_space(text: str, is_unsafe: Callable[[str], bool]) -> str:
    """把命中 ``is_unsafe`` 的字符逐个替换为空格；干净文本原样返回（保留 any() 快路径）。"""
    if not any(is_unsafe(ch) for ch in text):
        return text
    return "".join(" " if is_unsafe(ch) else ch for ch in text)


def scrub_spoofing_chars(text: str) -> str:
    """方向覆写 / 零宽 / 行分隔符 → 空格（展示面）/ Replace bidi & invisible format chars with spaces."""
    return replace_with_space(text, is_spoofing_char)


def scrub_diagnostic_chars(text: str) -> str:
    """不可见 / 方向覆写字符 → 空格（诊断面，镜像 rust ``scrub_diagnostic_chars``）/
    Replace invisible / bidi-control characters with spaces."""
    return replace_with_space(text, is_diagnostic_unsafe_char)
