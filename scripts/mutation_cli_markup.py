#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
#310 CLI 展示面 markup 安全（escape / exception_text 单一出口）的**可复现变异矩阵**（dev-only，不进 CI）。

背景：验收要求「拆掉安全出口即转红」——把每个不变量逐个注入为 mutation，运行对应定向用例，断言必须转红
（KILLED）。全部 mutation 在 ``try/finally`` 内应用与还原，任何中断都会把源文件恢复原样；结束前逐字节
校验还原成功。

运行（不要用 ``uv run``，避免在 worktree 内重建环境；本脚本会临时改写源码，勿与编辑/并发 run 同时进行）::

    python scripts/mutation_cli_markup.py            # 应用变异并跑定向用例
    python scripts/mutation_cli_markup.py --check    # 只读：校验各 old 片段仍唯一定位

进入变异循环前先跑 :func:`baseline`（每条变异的目标用例子集必须各自全绿，否则「失败」证明不了是变异造成的）；
子进程带硬超时（挂起不是 KILLED，且 ``finally`` 必须能还原）。备份目录按 PID 隔离（``mut310_<pid>_*``），
结束逐文件 sha256 校验还原。

有的变异靠**守卫测试**杀死（``test_markup_guard``）：静态守卫本身就是回归锁，``{escape(x)!r}`` 这类
静态可判定的形态不需要可达的运行时用例——这也是 #310 里 ``marketplace add`` trust 落盘 WARN 行的唯一锁
（marketplace 名受 kebab 校验约束，运行时构造不出带方括号的名字）。

退出码：全部 KILLED → 0；任一 SURVIVED / SETUP-FAIL → 1。
"""

from __future__ import annotations

import hashlib
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
_PYTEST_TIMEOUT_S = 300  # 子进程硬超时：挂起时不得让父进程抱着**变异态**源码一起挂死

CLI_INIT = "a2c_smcp/computer/cli/commands/__init__.py"
SETTINGS = "a2c_smcp/computer/cli/commands/settings.py"
PLUGIN = "a2c_smcp/computer/cli/commands/plugin.py"
MARKETPLACE = "a2c_smcp/computer/cli/commands/marketplace.py"
IDENTITY = "a2c_smcp/computer/cli/commands/identity.py"
HELP = "a2c_smcp/computer/cli/help.py"
UTILS = "a2c_smcp/computer/cli/utils.py"
DISPLAY = "a2c_smcp/computer/utils/display.py"
CLI_IO = "a2c_smcp/computer/inputs/cli_io.py"
INTERACTIVE = "a2c_smcp/computer/cli/interactive_impl.py"
MAIN = "a2c_smcp/computer/cli/main.py"
DIAGNOSTICS = "a2c_smcp/utils/diagnostics.py"
DISPLAY_CHARS = "a2c_smcp/utils/display_chars.py"
GUARD = "tests/unit_tests/computer/cli/test_markup_guard.py"

T_GUARD = "tests/unit_tests/computer/cli/test_markup_guard.py::TestMarkupGuard::test_all_cli_print_sinks_are_escape_safe"
T_SAFETY = "tests/unit_tests/computer/cli/test_markup_safety.py"
T_SETTINGS = "tests/unit_tests/computer/cli/test_settings.py"
T_APPROVAL = "tests/unit_tests/computer/cli/test_mcp_approval.py"
T_REPL_REDACTION = "tests/unit_tests/computer/cli/test_repl_error_redaction.py"

T_SINGLE_EXIT_TEXT = T_SAFETY + "::TestSingleExits::test_display_text_escapes_markup_and_neutralizes_controls"
T_SINGLE_EXIT_EXC = T_SAFETY + "::TestSingleExits::test_display_exception_redacts_and_escapes"
T_KV = T_SAFETY + "::TestParseKvPairsCredentialEcho::test_missing_colon_does_not_echo_value"
T_KV_KEY = T_SAFETY + "::TestParseKvPairsCredentialEcho::test_empty_key_does_not_echo_value"
T_EMIT = T_SAFETY + "::TestEmitSettingsErrors::test_hostile_field_renders_literally"
T_EMIT_SINGLE = T_SAFETY + "::TestEmitSettingsErrors::test_emit_is_the_single_exit_for_both_consumers"
T_IDENTITY = T_SAFETY + "::TestExceptionLines::test_identity_reset_failure_with_hostile_error"
T_STATUS_TABLE = T_SAFETY + "::TestTableCells::test_print_status_renders_hostile_cells"
T_OK_HELPER = T_SAFETY + "::TestDispatcherSinks::test_plugin_ok_helper_escapes"
T_HELP = T_SAFETY + "::TestDispatcherSinks::test_help_unknown_namespace_escapes"
T_EXC_BIDI = T_SAFETY + "::TestSingleExits::test_display_exception_scrubs_bidi_override"
T_EXC_BIDI_LOC = T_SAFETY + "::TestSingleExits::test_display_exception_scrubs_bidi_in_validation_loc"
T_DANGLING = T_SAFETY + "::TestDanglingIntentLine::test_reason_is_visible_not_swallowed"
T_MP_LEDGER = T_SAFETY + "::TestMarketplaceLedgerSinks::test_marketplace_list_renders_hostile_timestamp_and_sha"
T_MP_INFO = T_SAFETY + "::TestMarketplaceLedgerSinks::test_marketplace_info_renders_hostile_timestamp_and_sha"
T_PICKER = T_SAFETY + "::TestInputPickerSink::test_pick_table_renders_hostile_title_and_label"
T_WIDTH = T_SAFETY + "::TestColumnAlignment::test_padding_aligns_rows_with_different_bracket_counts"
T_WIDTH_CALLSITE = T_SAFETY + "::TestColumnAlignment::test_ambiguous_candidates_render_aligned_columns"
T_WIDTH_CTRL = T_SAFETY + "::TestColumnAlignment::test_display_width_counts_escaped_control_chars"
T_DOUBLE_ESCAPE = (
    T_SAFETY + "::TestNoDoubleEscaping::test_settings_edit_failure_keeps_brackets_literal"
)
T_REPL_HELPER = T_REPL_REDACTION + "::test_repl_failure_line_redacts_payload_and_keeps_markup_valid"
T_HELPER_TEXT = (
    "tests/unit_tests/computer/cli/test_markup_guard.py::TestSingleExitBodies::test_display_text_body_keeps_both_steps"
)
T_HELPER_EXC = (
    "tests/unit_tests/computer/cli/test_markup_guard.py::TestSingleExitBodies::test_display_exception_body_keeps_three_steps"
)
T_HELPER_REPL = (
    "tests/unit_tests/computer/cli/test_markup_guard.py::TestSingleExitBodies::test_repl_failure_line_keeps_redaction_and_escape"
)
T_REPR_EXACT = T_SAFETY + "::TestDisplayRepr::test_matches_escape_repr_for_ordinary_values"
T_REPR_ORDER = T_SAFETY + "::TestDisplayRepr::test_repr_happens_before_escape"
T_REPR_CUSTOM = T_SAFETY + "::TestDisplayRepr::test_custom_repr_controls_are_scrubbed"
T_REPR_BODY = GUARD + "::TestSingleExitBodies::test_display_repr_body_keeps_repr_before_escape"
T_WIDTH_WIDE = T_SAFETY + "::TestDisplayWidthPrecision::test_counts_wide_and_combining_cells"
T_WIDTH_RENDERED = T_SAFETY + "::TestDisplayWidthPrecision::test_matches_rendered_width_for_backslash_and_markup"
T_WIDTH_TAB = T_SAFETY + "::TestDisplayWidthPrecision::test_tab_is_documented_limitation"
T_GUARD_CHANNELS = GUARD + "::TestGuardAdditionalMarkupChannels::test_rule_status_input_sinks_are_flagged"
T_GUARD_REBINDING = GUARD + "::TestGuardImportRebinding::test_unsafe_rebinding_is_flagged"
T_GUARD_SAFE_REBINDING = GUARD + "::TestGuardImportRebinding::test_safe_scoped_imports_are_not_flagged"
T_GUARD_BAD_SHAPES = GUARD + "::TestGuardDetectsKnownBadShapes::test_known_bad_shape_is_flagged"
T_REPL_LOC = T_REPL_REDACTION + "::test_repl_failure_line_redacts_userinfo_in_validation_loc"
T_DIAG_LOC = "tests/unit_tests/utils/test_diagnostics.py::test_exception_text_redacts_userinfo_in_validation_loc"
T_DIAG_BIDI_LOC = "tests/unit_tests/utils/test_diagnostics.py::test_exception_text_scrubs_bidi_in_validation_loc"
T_DIAG_PROSE = "tests/unit_tests/utils/test_diagnostics.py::test_exception_text_scrubs_bidi_in_generic_prose"
T_DIAG_LOG_SINK = "tests/unit_tests/utils/test_diagnostics.py::test_exception_text_bidi_scrubbed_at_real_log_sink"
T_DIAG_DEFAULT = "tests/unit_tests/utils/test_diagnostics.py::test_pydantic_error_text_redacts_loc_by_default"
T_PLUGIN_POOL = (
    "tests/unit_tests/computer/inputs/test_plugin_inputs_prefix.py::test_plugin_input_validation_warning_redacts_credential_loc_key"
)
T_GUARD_CLASS_SCOPE = GUARD + "::TestGuardClassScope"
T_SCRUB_RANGES = (
    "tests/unit_tests/computer/settings/test_schema.py::TestScrubDiagnosticChars::test_replaces_bidi_and_line_separators"
)


@dataclass(frozen=True)
class Mutation:
    name: str
    edits: tuple[tuple[str, str, str], ...]  # (file, old, new)
    tests: tuple[str, ...]


MUTATIONS: tuple[Mutation, ...] = (
    Mutation(
        "M1 单一出口 display_text 去掉 markup 转义",
        ((DISPLAY, "    return escape(_escape_controls_keep_whitespace(text))", "    return _escape_controls_keep_whitespace(text)"),),
        (T_SINGLE_EXIT_TEXT, T_OK_HELPER, T_STATUS_TABLE, T_HELPER_TEXT),
    ),
    Mutation(
        "M2 单一出口 display_text 去掉控制字符清洗",
        ((DISPLAY, "    return escape(_escape_controls_keep_whitespace(text))", "    return escape(text)"),),
        (T_SINGLE_EXIT_TEXT, T_STATUS_TABLE, T_OK_HELPER),
    ),
    Mutation(
        "M3 单一出口 display_exception 去掉 markup 转义",
        ((DISPLAY, "    return escape(_scrub_spoofing_chars(exception_text(exc)))", "    return exception_text(exc)"),),
        (T_SINGLE_EXIT_EXC, T_HELPER_EXC),
    ),
    Mutation(
        "M4 单一出口 display_exception 回退 str(exc)（丢脱敏）",
        (
            (
                DISPLAY,
                "    return escape(_scrub_spoofing_chars(exception_text(exc)))",
                "    return escape(str(exc))",
            ),
        ),
        (T_IDENTITY, T_SINGLE_EXIT_EXC, T_EXC_BIDI, T_EXC_BIDI_LOC),
    ),
    Mutation(
        "M5 settings 错误 printer 去掉 escape",
        ((CLI_INIT, '        stream.print(f"[yellow]{escape(line)}[/yellow]")', '        stream.print(f"[yellow]{line}[/yellow]")'),),
        (T_EMIT, T_SETTINGS + "::test_settings_commands_escape_markup_in_error_lines"),
    ),
    Mutation(
        "M6 settings 消费者回退成本地裸循环（绕开单一出口）",
        (
            (
                SETTINGS,
                "    emit_settings_errors(errors, stream=console_err)",
                '    for line in format_settings_errors(errors):\n        console_err.print(f"[yellow]{line}[/yellow]")',
            ),
            (
                SETTINGS,
                "from a2c_smcp.computer.cli.commands import (\n    emit_settings_errors,",
                "from a2c_smcp.computer.cli.commands import (\n    format_settings_errors,",
            ),
        ),
        (T_EMIT, T_EMIT_SINGLE),
    ),
    Mutation(
        "M7 审批门绕开单一出口（回到自带循环）",
        (
            (
                PLUGIN,
                "    emit_settings_errors(resolved_st.errors, stream=console)",
                '    for line in format_settings_errors(resolved_st.errors):\n        console.print(f"[yellow]{escape(line)}[/yellow]")',
            ),
            (
                PLUGIN,
                "    build_mcp_callbacks,\n    emit_settings_errors,",
                "    build_mcp_callbacks,\n    format_settings_errors,",
            ),
        ),
        (T_EMIT_SINGLE,),
    ),
    Mutation(
        "M8 REPL 兜底绕开单一出口（退回裸 {exc}）",
        (
            (
                INTERACTIVE,
                '    return f"[red]执行失败 / Failed: {display_exception(exc)}[/red]',
                '    return f"[red]执行失败 / Failed: {exc}[/red]',
            ),
        ),
        (T_REPL_HELPER, T_HELPER_REPL),
    ),
    Mutation(
        "M9 parse_kv_pairs 回退成回显原始段（凭据泄漏）",
        (
            (
                UTILS,
                '            raise ValueError(f"第 {idx} 个键值对缺少 \':\'（应为 key:value 形式）")',
                '            raise ValueError(f"无效的键值对: {seg}，应为 key:value 形式")',
            ),
        ),
        (T_KV,),
    ),
    Mutation(
        "M10 parse_kv_pairs 键名为空时回显原始段",
        (
            (
                UTILS,
                '            raise ValueError(f"第 {idx} 个键值对的键名为空（应为 key:value 形式）")',
                '            raise ValueError(f"无效的键名: \'{seg}\'")',
            ),
        ),
        (T_KV_KEY,),
    ),
    Mutation(
        "M11 identity 失败行回退裸 {e}",
        (
            (
                IDENTITY,
                '        console_err.print(f"[red]❌ 重置失败 / reset failed: {display_exception(e)}[/red]")',
                '        console_err.print(f"[red]❌ 重置失败 / reset failed: {e}[/red]")',
            ),
        ),
        (T_IDENTITY, T_GUARD),
    ),
    Mutation(
        "M12 _ok 通用 sink 回退裸 {msg}",
        ((PLUGIN, '    console.print(f"[green]✓ {display_text(msg)}[/green]")', '    console.print(f"[green]✓ {msg}[/green]")'),),
        (T_OK_HELPER, T_GUARD),
    ),
    Mutation(
        "M13 Table 单元格回退 str（print_status 的 office_id）",
        (
            (
                UTILS,
                '            display_text(office_id) if office_id else "[dim]未加入 / Not joined[/dim]",',
                '            str(office_id) if office_id else "[dim]未加入 / Not joined[/dim]",',
            ),
        ),
        (T_STATUS_TABLE, T_GUARD),
    ),
    Mutation(
        "M14 help 未知 namespace 回退 !r（repr 不防 markup）",
        ((HELP, "unknown namespace: {display_repr(namespace)} (try 'help')", "unknown namespace: {namespace!r} (try 'help')"),),
        (T_HELP, T_GUARD),
    ),
    Mutation(
        "M15 marketplace trust WARN 回退 escape(x)!r（repr 在 escape 之后）",
        (
            (
                MARKETPLACE,
                '            f"[yellow]! added {display_repr(final_name)} but failed to persist its trust entry: ',
                '            f"[yellow]! added {escape(final_name)!r} but failed to persist its trust entry: ',
            ),
        ),
        (T_GUARD,),
    ),
    Mutation(
        "M16 审批门 mcp.json 摘要行回退裸插值",
        (
            (
                PLUGIN,
                '        console.print(f"[yellow]{escape(mcp_declaration_error_line(e))}[/yellow]")',
                '        console.print(f"[yellow]{mcp_declaration_error_line(e)}[/yellow]")',
            ),
        ),
        (T_GUARD,),
    ),
    Mutation(
        "M17 main.py 启动参数解析失败回退裸 {e}",
        (
            (
                MAIN,
                '                    console.print(f"[red]启动参数解析失败 / Failed to parse CLI params: {display_exception(e)}[/red]")',
                '                    console.print(f"[red]启动参数解析失败 / Failed to parse CLI params: {e}[/red]")',
            ),
        ),
        (T_GUARD,),
    ),
    Mutation(
        "M18 settings `_err` 前双重转义（已 export 的文本再进 `_err`）",
        (
            (
                SETTINGS,
                'f"editor failed: {exception_text(e)}"',
                'f"editor failed: {display_exception(e)}"',
            ),
            (
                SETTINGS,
                "from a2c_smcp.computer.cli.utils import console, console_err",
                "from a2c_smcp.computer.cli.utils import console, console_err, display_exception",
            ),
        ),
        (T_DOUBLE_ESCAPE,),
    ),
    Mutation(
        "M19 输入选择器表格 title/label 回退裸插值（cli_io）",
        (
            (CLI_IO, "    table = Table(title=display_text(message))", "    table = Table(title=message)"),
        ),
        (T_GUARD, T_PICKER),
    ),
    Mutation(
        "M20 display_exception 去 Cf 清洗（幂等防线退化）",
        (
            (
                DISPLAY,
                "    return escape(_scrub_spoofing_chars(exception_text(exc)))",
                "    return escape(exception_text(exc))",
            ),
        ),
        (T_HELPER_EXC,),
    ),
    Mutation(
        "M21 dangling 行外层方括号不转义（reason 被当标签吞掉）",
        (
            (
                PLUGIN,
                "{escape(f'[{reason}]')}",
                "[{escape(str(reason))}]",
            ),
        ),
        (T_DANGLING,),
    ),
    Mutation(
        "M22 marketplace 账本 lastUpdated/sha 退回 escape（不清 Cc/Cf）",
        (
            (
                MARKETPLACE,
                '            display_text(rec.get("lastUpdated") or "—"),\n'
                '            display_text(sha[:10]) if sha else "—",',
                '            escape(str(rec.get("lastUpdated") or "—")),\n'
                '            escape(sha[:10]) if sha else "—",',
            ),
        ),
        (T_MP_LEDGER,),
    ),
    Mutation(
        "M23 列宽回退 len() 近似（CJK / 反斜杠错位）",
        (
            (
                DISPLAY,
                "    return cell_len(Text.from_markup(display_text(value)).plain)",
                "    text = _scrub_spoofing_chars(str(value))\n"
                "    return len(_escape_controls_keep_whitespace(text))",
            ),
        ),
        (T_WIDTH_WIDE, T_WIDTH_RENDERED, T_WIDTH_TAB),
    ),
    Mutation(
        "M24 删掉 _padding 生产调用点（只留 helper 自证）",
        (
            (
                INTERACTIVE,
                '                f"{_padding(cand.bundle_id, width)}  {display_text(cand.name)}  '
                '({display_text(cand.attribution)})[/yellow]"',
                '                f"  {display_text(cand.name)}  ({display_text(cand.attribution)})[/yellow]"',
            ),
        ),
        (T_WIDTH_CALLSITE,),
    ),
    Mutation(
        "M25 display_repr 去 markup 转义（回退裸 repr）",
        ((DISPLAY, "    return display_text(repr(value))", "    return repr(value)"),),
        (T_REPR_EXACT, T_REPR_ORDER, T_REPR_CUSTOM, T_REPR_BODY),
    ),
    Mutation(
        "M26 display_repr 顺序反转（escape 后再 repr）",
        ((DISPLAY, "    return display_text(repr(value))", "    return repr(display_text(value))"),),
        (T_REPR_EXACT, T_REPR_ORDER, T_REPR_BODY),
    ),
    Mutation(
        "M28 守卫 console.rule 通道失效",
        (
            (
                GUARD,
                '_CONSOLE_TEXT_METHODS = {"rule": "title", "status": "status", "input": "prompt"}',
                '_CONSOLE_TEXT_METHODS = {"status": "status", "input": "prompt"}',
            ),
        ),
        (T_GUARD_CHANNELS,),
    ),
    Mutation(
        "M29 守卫 console.status 通道失效",
        (
            (
                GUARD,
                '_CONSOLE_TEXT_METHODS = {"rule": "title", "status": "status", "input": "prompt"}',
                '_CONSOLE_TEXT_METHODS = {"rule": "title", "input": "prompt"}',
            ),
        ),
        (T_GUARD_CHANNELS,),
    ),
    Mutation(
        "M30 守卫 console.input 通道失效",
        (
            (
                GUARD,
                '_CONSOLE_TEXT_METHODS = {"rule": "title", "status": "status", "input": "prompt"}',
                '_CONSOLE_TEXT_METHODS = {"rule": "title", "status": "status"}',
            ),
        ),
        (T_GUARD_CHANNELS,),
    ),
    Mutation(
        "M31 绑定收集把任何 ImportFrom 都当安全（复现同名重绑定假阴）",
        (
            (
                GUARD,
                "self._bind(alias.asname or alias.name, node, safe=alias.name in allowed)",
                "self._bind(alias.asname or alias.name, node, safe=True)",
            ),
        ),
        (T_GUARD_REBINDING,),
    ),
    Mutation(
        "M32 诊断面显式码位表失效",
        (
            (
                DISPLAY_CHARS,
                "    return any(low <= code <= high for low, high in DIAGNOSTIC_UNSAFE_RANGES)",
                "    return False",
            ),
        ),
        (T_SCRUB_RANGES, "tests/unit_tests/utils/test_display_chars.py::test_both_criteria_scrub_explicit_ranges_to_space"),
    ),
    Mutation(
        "M33 展示面 spoofing 判据失效",
        (
            (
                DISPLAY_CHARS,
                "    return unicodedata.category(ch) in SPOOFING_CATEGORIES",
                "    return False",
            ),
        ),
        (T_EXC_BIDI, T_EXC_BIDI_LOC),
    ),
    Mutation(
        "M34 守卫忽略函数体绑定（lazy-import 场景失效）",
        (
            (
                GUARD,
                "        bind_arguments(scope.args)\n"
                "        for statement in scope.body:\n"
                "            collector.visit(statement)\n"
                "    elif isinstance(scope, ast.Lambda):",
                "        bind_arguments(scope.args)\n"
                "    elif isinstance(scope, ast.Lambda):",
            ),
        ),
        (T_GUARD_SAFE_REBINDING,),
    ),
    Mutation(
        "M35 守卫类体作用域不跳过（方法/嵌套类假阴与假阳）",
        (
            (
                GUARD,
                "            if isinstance(current, ast.ClassDef) and chain:",
                "            if isinstance(current, ast.ClassDef) and False:",
            ),
        ),
        (T_GUARD_CLASS_SCOPE,),
    ),
    Mutation(
        "M36 exception_text 单一返回丢 Cf 清洗（直连日志可被方向覆写伪造）",
        (
            (
                DIAGNOSTICS,
                "        return scrub_spoofing_chars(text)",
                "        return text",
            ),
        ),
        (T_DIAG_BIDI_LOC, T_DIAG_PROSE, T_DIAG_LOG_SINK),
    ),
    Mutation(
        "M37 pydantic_error_text 默认段漏斗失活（直连调用方回显凭据）",
        (
            (
                DIAGNOSTICS,
                "    sanitize_segment: Callable[[str], str] | None = sanitize_segment_for_diagnostics,",
                "    sanitize_segment: Callable[[str], str] | None = None,",
            ),
        ),
        (T_REPL_LOC, T_DIAG_LOC, T_DIAG_DEFAULT, T_PLUGIN_POOL),
    ),
    Mutation(
        "M38 helper 自证只看存在性（混合/附加表达式假阴）",
        (
            (
                GUARD,
                "    return _is_safe_expr(node.value, safe_names) or _is_safe_padding_expr(node.value, numeric_names, safe_names)",
                "    return any(isinstance(sub, ast.Call) and _call_name(sub) in "
                '{"escape", "display_text", "display_exception", "display_repr", "display_width"} '
                "for sub in ast.walk(node.value))",
            ),
        ),
        (T_GUARD_BAD_SHAPES,),
    ),
    Mutation(
        "M39 helper 名称后续重绑定仍按已自证放行",
        (
            (
                GUARD,
                "        if binding is not None and binding.position == definition:",
                "        if binding is not None:",
            ),
        ),
        (T_GUARD_BAD_SHAPES,),
    ),
    Mutation(
        "M40 守卫 f-string 自证忽略 !r / !s 转换（escape(x)!r 假阴）",
        (
            (
                GUARD,
                "        return all(_is_safe_fragment(v, safe_names) for v in node.values)",
                "        return all("
                "_is_safe_expr(v.value, safe_names) if isinstance(v, ast.FormattedValue) else True "
                "for v in node.values)",
            ),
        ),
        (T_GUARD_BAD_SHAPES,),
    ),
    Mutation(
        "M41 display_width 数值出口不按绑定判定（局部遮蔽假阴）",
        (
            (
                GUARD,
                "        if name == \"display_width\":\n            return name in safe_names",
                "        if name == \"display_width\":\n            return True",
            ),
        ),
        (T_GUARD_BAD_SHAPES,),
    ),
)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


_ACTIVE_BACKUPS: dict[str, tuple[str, Path]] = {}


def _restore_active() -> None:
    for rel, (digest, tmp) in list(_ACTIVE_BACKUPS.items()):
        shutil.copy2(tmp, ROOT / rel)
        assert _digest(ROOT / rel) == digest, f"restore failed: {rel}"
        _ACTIVE_BACKUPS.pop(rel, None)


def _sig_handler(signum: int, _frame: object) -> None:
    _restore_active()
    raise SystemExit(128 + signum)


def _classify(proc: subprocess.CompletedProcess[str], tests: tuple[str, ...]) -> tuple[str, str]:
    """KILLED 判据：**仅** pytest 返回 1（有用例失败）且输出确实列出目标用例失败。

    ``returncode != 0`` 不足以证明变异被杀死（解释器缺失 / 收集错误 / 超时都会非 0）；
    目标用例名出现才说明是**该变异**打红了目标。
    """
    out = proc.stdout + proc.stderr
    tail = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    if proc.returncode == 0:
        return "SURVIVED", tail
    if proc.returncode == 1:
        names = [t.rsplit("::", 1)[-1] for t in tests]
        if all(name in out for name in names):
            return "KILLED", tail
        return "ERROR(目标用例未失败)", tail
    return f"ERROR(rc={proc.returncode})", tail


def check() -> int:
    """只读校验：每条 mutation 的 ``old`` 片段仍能在当前源码中唯一定位。"""
    ok = True
    for mutation in MUTATIONS:
        for rel, old, _new in mutation.edits:
            text = (ROOT / rel).read_text(encoding="utf-8")
            count = text.count(old)
            if count != 1:
                print(f"{mutation.name}: CHECK-FAIL ({rel}: occurrence={count})")
                ok = False
    print("CHECK: OK" if ok else "CHECK: FAILED")
    return 0 if ok else 1


def baseline() -> int:
    """变异前**按每条变异的用例子集**各跑一遍：**必须全绿**，否则任何「失败」都证明不了是变异造成的。

    与 #211 的 M3 假杀死同型教训：目标用例若因无关原因（import/env 漂移、夹具坏）本就为红，``_classify``
    会把它误判成 KILLED。**必须按子集而非并集**：并集里绿、单跑为红（顺序/状态依赖）的用例仍会让该条变异
    的独立运行被误判。任一子集不为绿即终止，不进入变异循环。
    """
    for mutation in MUTATIONS:
        try:
            proc = subprocess.run(
                [PY, "-m", "pytest", *mutation.tests, "-q", "-p", "no:cacheprovider"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=_PYTEST_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            print(f"{mutation.name}: BASELINE-TIMEOUT")
            return 1
        if proc.returncode != 0:
            print(f"{mutation.name}: BASELINE-FAIL（剧本本身不绿，KILLED 无意义）")
            print(proc.stdout[-2000:])
            return 1
    print(f"BASELINE: OK（{len(MUTATIONS)} 条变异的用例子集各自全绿）")
    return 0


def main(argv: list[str]) -> int:
    if "--check" in argv:
        return check()
    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    if baseline() != 0:
        return 1

    backup_dir = Path(tempfile.mkdtemp(prefix=f"mut310_{__import__('os').getpid()}_"))
    failures: list[str] = []
    killed = 0
    for mutation in MUTATIONS:
        backups: dict[str, tuple[str, Path]] = {}
        try:
            applied = True
            for rel, old, new in mutation.edits:
                path = ROOT / rel
                if rel not in backups:
                    tmp = backup_dir / f"{len(backups)}_{path.name}.bak"
                    shutil.copy2(path, tmp)
                    backups[rel] = (_digest(path), tmp)
                text = path.read_text(encoding="utf-8")
                if text.count(old) != 1:
                    print(f"{mutation.name}: SETUP-FAIL ({rel}: occurrence={text.count(old)})")
                    failures.append(mutation.name)
                    applied = False
                    break
                path.write_text(text.replace(old, new, 1), encoding="utf-8")
            if not applied:
                continue
            _ACTIVE_BACKUPS.update(backups)
            try:
                proc = subprocess.run(
                    [PY, "-m", "pytest", *mutation.tests, "-q", "-p", "no:cacheprovider"],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=_PYTEST_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                print(f"{mutation.name}: TIMEOUT（不计 KILLED）")
                failures.append(mutation.name)
                continue
            status, tail = _classify(proc, mutation.tests)
            print(f"{mutation.name}: {status}  [{tail}]")
            if status == "KILLED":
                killed += 1
            else:
                failures.append(mutation.name)
        finally:
            for rel, (digest, tmp) in backups.items():
                shutil.copy2(tmp, ROOT / rel)
                assert _digest(ROOT / rel) == digest, f"restore failed: {rel}"
                _ACTIVE_BACKUPS.pop(rel, None)

    print(f"\nRESULT: {killed}/{len(MUTATIONS)} KILLED")
    if failures:
        print("NOT KILLED: " + "; ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
