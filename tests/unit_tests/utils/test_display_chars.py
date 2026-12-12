# -*- coding: utf-8 -*-
"""不可见字符判据的单一源与对拍（#322 C）。

display 面（``Cf``/``Zl``/``Zp`` → 空格）与 settings 诊断面（``Cc``/``Cs`` + 显式方向/行分隔码位表 →
空格）是**刻意不同**的两套语义：

- 诊断面把 ``Cc`` 也变空格（散文行不得有 ESC / 换行）；
- 展示面保留 ``Cc`` 的 ``\\xNN`` 可见转义，但覆盖**全部** ``Cf``（不只显式表）。

共享的是「哪些方向/行分隔码位必须清掉」这份显式表与替换原语。本文件既锁共享不变式
（显式表 ⊆ 展示面类别集），也锁刻意分歧，防止两份判据无声漂移。
"""

from __future__ import annotations

import unicodedata

import pytest

from a2c_smcp.utils.display_chars import (
    DIAGNOSTIC_UNSAFE_RANGES,
    SPOOFING_CATEGORIES,
    is_diagnostic_unsafe_char,
    is_spoofing_char,
    scrub_diagnostic_chars,
    scrub_spoofing_chars,
)


def _codepoints_in_ranges() -> list[int]:
    return [code for low, high in DIAGNOSTIC_UNSAFE_RANGES for code in range(low, high + 1)]


def _explicit_spoofing_codes() -> list[int]:
    """显式表里**已分配**为 Cf/Zl/Zp 的码位（排除连续 range 里的未分配保留槽）。"""
    return [code for code in _codepoints_in_ranges() if unicodedata.category(chr(code)) in SPOOFING_CATEGORIES]


def test_explicit_ranges_are_in_spoofing_categories_or_reserved() -> None:
    """显式码位表必须落在展示面类别集内；连续 range 中的未分配保留槽（Cn）单独记录。"""
    for code in _codepoints_in_ranges():
        ch = chr(code)
        category = unicodedata.category(ch)
        assert category in SPOOFING_CATEGORIES or category == "Cn", f"U+{code:04X} 类别 {category} 不在展示面判据内"
        assert is_diagnostic_unsafe_char(ch), f"U+{code:04X} 未被诊断面判据命中"
        if category in SPOOFING_CATEGORIES:
            assert is_spoofing_char(ch), f"U+{code:04X} 未被展示面判据命中"


@pytest.mark.parametrize("code", _explicit_spoofing_codes())
def test_both_criteria_scrub_explicit_ranges_to_space(code: int) -> None:
    """显式表里的已分配码位由两套判据同 scrub 为空格（方向/行分隔是共同底线）。"""
    ch = chr(code)
    assert scrub_spoofing_chars(f"a{ch}b") == "a b"
    assert scrub_diagnostic_chars(f"a{ch}b") == "a b"


def test_reserved_slot_in_explicit_range_documented() -> None:
    """U+2065 是 U+2060–U+206F 连续 range 里的未分配槽（Cn）：诊断面按 range 覆盖，展示面按类别不覆盖。

    这不是漂移，而是 range 表（镜像 rust）与类别判据的已知交集；改动任一侧都会让本用例变红。
    """
    reserved = chr(0x2065)
    assert unicodedata.category(reserved) == "Cn"
    assert is_diagnostic_unsafe_char(reserved)
    assert not is_spoofing_char(reserved)


def test_intentional_divergence_controls_and_extra_cf() -> None:
    """刻意分歧：诊断面清 Cc、展示面保留可见转义；展示面清全部 Cf、诊断面只清显式表。"""
    esc = "\x1b"
    assert scrub_diagnostic_chars(f"a{esc}b") == "a b"  # Cc → 空格
    assert scrub_spoofing_chars(f"a{esc}b") == f"a{esc}b"  # Cc 不在展示面类别集（由出口转成 \x1b）

    soft_hyphen = "\u00ad"  # Cf，但不在显式码位表
    assert is_spoofing_char(soft_hyphen)
    assert not is_diagnostic_unsafe_char(soft_hyphen)
    assert scrub_spoofing_chars(f"a{soft_hyphen}b") == "a b"
    assert scrub_diagnostic_chars(f"a{soft_hyphen}b") == f"a{soft_hyphen}b"


def test_clean_text_is_returned_unchanged() -> None:
    for text in ["acme.source.url — 普通文本", "a b c"]:
        assert scrub_spoofing_chars(text) == text
        assert scrub_diagnostic_chars(text) == text
