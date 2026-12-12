# -*- coding: utf-8 -*-
"""CLI 展示面 markup 安全的**真实 sink** 用例（#310）/ Real-sink markup safety tests.

与 ``test_markup_guard.py`` 的分工：守卫是静态的「所有打印点都走安全出口」回归锁，本文件证明
**收口后的真实渲染路径**在恶意输入下既不抛 ``MarkupError``、也不吞掉文本，且凭据不回显。

输入向量统一为：``[/]``（rich 结束标签，实测抛 MarkupError）、``[red]``（样式标签）、
反斜杠、``\\x1b``（ANSI 转义）、``\\x00``（NUL）。捕获方式遵循仓库既有做法：把被测模块自己的
``console`` / ``console_err`` 换成 ``Console(file=StringIO())``——``from ... import console`` 是按值
绑定，必须 patch 被测模块的属性，patch ``utils.console`` 无效。
"""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from a2c_smcp.computer.cli import help as help_cmd
from a2c_smcp.computer.cli.commands import identity as identity_cmd
from a2c_smcp.computer.cli.commands import plugin as plugin_cmd
from a2c_smcp.computer.cli.commands import skill as skill_cmd
from a2c_smcp.computer.cli.utils import (
    display_exception,
    display_text,
    parse_kv_pairs,
    print_mcp_config,
    print_status,
    print_tools,
)
from a2c_smcp.computer.settings.schema import SettingsScope, SettingsValidationError

HOSTILE = "[/]evil [red]y \\ \x1b \x00"  # 以无主 `[/]` 开头——未转义时 rich 必抛 MarkupError


def _sink(monkeypatch: pytest.MonkeyPatch, module: Any, attr: str = "console") -> io.StringIO:
    """把 ``module.console`` 换成可断言的 StringIO 渲染器 / Patch a module's console to a StringIO sink."""
    buf = io.StringIO()
    monkeypatch.setattr(module, attr, Console(file=buf, force_terminal=False, width=200))
    return buf


# ── 单一出口 ──────────────────────────────────────────────────────────────────
class TestSingleExits:
    """`display_text` / `display_exception` 是展示面唯一的两个安全出口。"""

    def test_display_text_escapes_markup_and_neutralizes_controls(self) -> None:
        rendered = display_text(HOSTILE)
        # 控制字符可见化（\xNN）， markup 被中和（渲染时不抛）
        assert "\\x1b" in rendered
        assert "\\x00" in rendered
        # 裸打印（外面不套开标签）：转义一旦缺失，开头那个无主 `[/]` 会立刻抛 MarkupError
        Console(file=io.StringIO(), force_terminal=False).print(rendered)

    def test_display_exception_redacts_and_escapes(self) -> None:
        from pydantic import BaseModel, ValidationError

        class _Payload(BaseModel):
            token: int

        try:
            _Payload(token="SUPER_SECRET_TOKEN[/]")
        except ValidationError as exc:
            rendered = display_exception(exc)
        else:  # pragma: no cover - 构造必失败
            raise AssertionError("expected ValidationError")

        # 裸打印，避免外层 `[red]` 把无主 `[/]` 吸收掉而漏判
        Console(file=io.StringIO(), force_terminal=False).print(rendered)
        # 脱敏判别力：pydantic `__str__` 会内嵌 `input_value=…`，必须被 exception_text 拦掉
        assert "SUPER_SECRET_TOKEN" not in rendered
        assert "token" in rendered  # 仍能定位到出错字段

        # markup 判别力：非 pydantic 异常走散文通道，恶意文本原样保留（只脱敏、不转义会在此抛）
        plain = display_exception(ValueError(HOSTILE))
        Console(file=io.StringIO(), force_terminal=False).print(plain)

    def test_display_text_keeps_newlines_and_tabs(self) -> None:
        """多行 tool description 是常态：换行/制表符必须原样保留，否则表格变得不可读（审查 🟡3）。"""
        rendered = display_text("line1\nline2\ttabbed")
        assert rendered == "line1\nline2\ttabbed"

    def test_display_text_scrubs_bidi_override(self) -> None:
        """方向覆写能把终端后半行倒序显示——与 settings 诊断面同口径，替换为空格（审查 🟡4）。"""
        rendered = display_text("safe\u202eevil")
        assert "\u202e" not in rendered
        assert rendered.startswith("safe evil")

    def test_display_exception_scrubs_bidi_override(self) -> None:
        """`exception_text` 只处理 Cc/Cs，方向覆写会直通——`display_exception` 必须自己补清（审查 🟡1）。"""
        rendered = display_exception(ValueError("safe\u202eevil"))
        assert "\u202e" not in rendered
        assert rendered.startswith("safe evil")

    def test_display_exception_scrubs_bidi_in_validation_loc(self) -> None:
        """pydantic 的 `loc` 段同样是不可信文本（手编 env 键），RLO 不能直通（审查 🟡1）。"""
        from pydantic import BaseModel, ValidationError

        class _Env(BaseModel):
            env: dict[str, int]

        try:
            _Env(env={"safe\u202eevil": "not-an-int"})
        except ValidationError as exc:
            rendered = display_exception(exc)
        else:  # pragma: no cover - 构造必失败
            raise AssertionError("expected ValidationError")
        assert "\u202e" not in rendered

    def test_display_exception_never_raises(self) -> None:
        class _Broken(Exception):
            def __str__(self) -> str:  # noqa: D105 - 故意抛，验证二级出口不会二次抛出
                raise RuntimeError("boom")

        assert display_exception(_Broken()) .startswith("<unprintable")


# ── 凭据不回显（#289 遗留 / #310 去值化）────────────────────────────────────────
class TestParseKvPairsCredentialEcho:
    """`parse_kv_pairs` 的错误文案只报位置与形状，**绝不回显原文**。"""

    def test_missing_colon_does_not_echo_value(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            parse_kv_pairs("SUPER_SECRET_TOKEN")
        assert "SUPER_SECRET_TOKEN" not in str(excinfo.value)
        assert "第 1 个键值对" in str(excinfo.value)

    def test_empty_key_does_not_echo_value(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            parse_kv_pairs(":SUPER_SECRET_TOKEN")
        assert "SUPER_SECRET_TOKEN" not in str(excinfo.value)
        assert "键名为空" in str(excinfo.value)

    def test_index_counts_non_empty_segments(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            parse_kv_pairs("a:1, ,bad")
        assert "第 2 个" in str(excinfo.value)  # 空段不计入

    def test_echoing_caller_still_markup_safe(self) -> None:
        """调用方把 ``{e}`` 换成 ``display_exception(e)`` 后，即使文案含括号也不会炸。"""
        with pytest.raises(ValueError) as excinfo:
            parse_kv_pairs("[/]")
        line = f"[red]{display_exception(excinfo.value)}[/red]"
        Console(file=io.StringIO(), force_terminal=False).print(line)


# ── settings 错误单一 printer ─────────────────────────────────────────────────
class TestEmitSettingsErrors:
    """`settings show/get` 与启动期审批门共用同一 printer（`format_settings_errors` → escape）。"""

    def test_hostile_field_renders_literally(self, capsys: pytest.CaptureFixture[str]) -> None:
        from a2c_smcp.computer.cli.commands import settings as settings_cmd

        errors = [SettingsValidationError(scope=SettingsScope.USER, field=HOSTILE, reason=HOSTILE)]
        settings_cmd._emit_errors(errors)
        err = "".join(capsys.readouterr().err.split())
        assert "settings.json[user]" in err  # scope 文本未被当作样式吞掉
        assert "[/]" in err  # 原文可见（渲染后还原）

    def test_emit_is_the_single_exit_for_both_consumers(self) -> None:
        """两个消费者都必须经 :func:`emit_settings_errors`，不得再各写一遍循环（AST 断言，抗格式化）。"""
        import ast
        from pathlib import Path

        root = Path(__file__).resolve().parents[4] / "a2c_smcp" / "computer" / "cli" / "commands"
        for name in ("settings.py", "plugin.py"):
            tree = ast.parse((root / name).read_text(encoding="utf-8"))
            calls = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("emit_settings_errors")
            ]
            assert calls, f"{name} 未调用单一出口 emit_settings_errors"
            loops = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.For) and "format_settings_errors" in ast.unparse(node.iter)
            ]
            assert not loops, f"{name} 又出现了自己的 format_settings_errors 循环（绕开单一出口）"


# ── 异常回显 ──────────────────────────────────────────────────────────────────
class TestExceptionLines:
    def test_identity_reset_failure_with_hostile_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        buf = _sink(monkeypatch, identity_cmd, "console_err")

        def _boom(*_a: Any, **_k: Any) -> str:
            raise identity_cmd.ComputerIdentityError(HOSTILE)

        monkeypatch.setattr(identity_cmd, "reset_computer_id", _boom)
        assert identity_cmd.reset_identity_cli(env={}) == 1
        out = buf.getvalue()
        assert "重置失败" in out
        assert "\\x1b" in out  # 控制字符已可见化，未原样写进终端


# ── Table 单元格通道（#310 新增覆盖面）─────────────────────────────────────────
class TestTableCells:
    def _fake_comp(self) -> SimpleNamespace:
        client = SimpleNamespace(
            connected=True,
            office_id="office[/]x",
            namespaces={"NS[/]\x1b": "sid[/]1"},
            eio=SimpleNamespace(base_url="http://host/[/]", sid="sid[/]0"),
        )
        statuses = [
            SimpleNamespace(name="srv[/]\x00", bundle_id="bid[/]", activation=None, connection=None),
        ]
        manager = SimpleNamespace(get_server_runtime_statuses=lambda: statuses)
        return SimpleNamespace(socketio_client=client, mcp_manager=manager)

    def test_print_status_renders_hostile_cells(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from a2c_smcp.computer.cli import utils as cli_utils

        buf = _sink(monkeypatch, cli_utils)
        print_status(self._fake_comp())
        out = buf.getvalue()
        assert "office[/]x" in out  # 控制台里仍是原字面量（rich 还原转义）
        assert "\\x1b" in out  # ESC 被转成可见形式
        assert "srv[/]" in out

    def test_print_mcp_config_renders_hostile_cells(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from a2c_smcp.computer.cli import utils as cli_utils

        buf = _sink(monkeypatch, cli_utils)
        print_mcp_config(
            {
                "servers": {"srv[/]": {"type": "stdio[/]", "disabled": False}},
                "inputs": [{"id": "in[/]", "type": "pick[/]", "description": HOSTILE}],
            }
        )
        out = buf.getvalue()
        assert "srv[/]" in out
        assert "in[/]" in out

    def test_print_tools_renders_hostile_cells(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from a2c_smcp.computer.cli import utils as cli_utils

        buf = _sink(monkeypatch, cli_utils)
        print_tools([{"name": "tool[/]", "description": HOSTILE, "return_schema": True}])
        out = buf.getvalue()
        assert "tool[/]" in out
        assert "\\x1b" in out

    def test_skill_list_renders_hostile_cells(self, monkeypatch: pytest.MonkeyPatch) -> None:
        buf = _sink(monkeypatch, skill_cmd)

        class _Registry:
            def all_refs(self) -> list[tuple[dict[str, Any], bool]]:
                return [({"name": "sk[/]", "source": "mp[/]"}, False)]

        assert skill_cmd.skill_list(_Registry()) == 0
        out = buf.getvalue()
        assert "sk[/]" in out
        assert "mp[/]" in out


# ── 分派器 / 成功行 sink ──────────────────────────────────────────────────────
class TestNoDoubleEscaping:
    """`_err` 内部已 escape：调用方只能传**脱敏后**的原文，不能再转义一次（审查 🔴1）。"""

    def test_settings_edit_failure_keeps_brackets_literal(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import subprocess
        from pathlib import Path

        from a2c_smcp.computer.cli.commands import settings as settings_cmd

        env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
        home = tmp_path / "home"
        home.mkdir()

        def _boom(*_a: Any, **_k: Any) -> None:
            # `$EDITOR` 的可执行名含方括号：转义一次后应是 `[weird]`，两次就成 `\[weird]`
            raise FileNotFoundError(2, "No such file", "/tmp/[weird]-editor")

        monkeypatch.setattr(subprocess, "run", _boom)
        code, _ = settings_cmd.settings_edit(home, env, editor="/tmp/[weird]-editor", cwd=Path.cwd())
        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert code != 0
        assert "editor failed" in out
        assert "[weird]" in out
        assert "\\[weird]" not in out, "双重转义：`_err` 已 escape，调用方不得再转一次"


class TestPluginLedgerSinks:
    """手编账本键 → 真实表格渲染（验收 #3 点名 plugin 名）。"""

    @staticmethod
    def _home_env(tmp_path: Any) -> tuple[Any, dict[str, str]]:
        home = tmp_path / "home"
        home.mkdir()
        return home, {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}

    def test_plugin_list_renders_hostile_ledger_key(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from a2c_smcp.computer.settings.store import save_installed_plugins

        home, env = self._home_env(tmp_path)
        save_installed_plugins(
            {"version": 1, "plugins": {"evil[/]\x1b[31m@acme": [{"scope": "user", "installPath": "/x"}]}},
            home=home,
        )
        buf = _sink(monkeypatch, plugin_cmd)
        assert plugin_cmd.plugin_list(home, env) == 0
        out = buf.getvalue()
        assert "evil[/]" in out, "转义后原文仍应可见"
        assert "\\x1b" in out, "账本键里的 ESC 必须被可见化，不能原样写进终端"

    def test_plugin_info_prefix_is_literal_not_swallowed(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """多 scope 时 `[user]` 前缀此前被 rich 当未知标签**吞掉**；转义后应字面出现。"""
        from a2c_smcp.computer.settings.store import save_installed_plugins

        home, env = self._home_env(tmp_path)
        save_installed_plugins(
            {
                "version": 1,
                "plugins": {
                    "audit@acme": [
                        {"scope": "user", "installPath": "/x"},
                        {"scope": "local", "installPath": "/y"},
                    ]
                },
            },
            home=home,
        )
        buf = _sink(monkeypatch, plugin_cmd)
        assert plugin_cmd.plugin_info(home, env, "audit@acme") == 0
        out = buf.getvalue()
        assert "[user]" in out
        assert "[local]" in out


class TestMarketplaceLedgerSinks:
    """手编账本字段 → 真实表格渲染（审查 🟡3）。"""

    def test_marketplace_info_renders_hostile_timestamp_and_sha(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from a2c_smcp.computer.cli.commands import marketplace as mp_cmd
        from a2c_smcp.computer.settings.store import save_known_marketplaces

        home = tmp_path / "home"
        home.mkdir()
        env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
        save_known_marketplaces(
            {
                "version": 1,
                "marketplaces": {
                    "acme": {
                        "source": {"type": "git", "url": "https://example.com/acme.git"},
                        "installLocation": str(tmp_path / "clone"),
                        "commitSha": "deadbeef\x1b[31m0000",
                        "lastUpdated": "2026-01-01\u202eT00:00:00Z",
                    }
                },
            },
            home,
            env,
        )
        buf = _sink(monkeypatch, mp_cmd)
        assert mp_cmd.marketplace_info(home, env, "acme") == 0
        out = buf.getvalue()
        assert "deadbeef" in out
        assert "\\x1b" in out, "commitSha 里的 ESC 必须可见化"
        assert "\u202e" not in out, "lastUpdated 里的方向覆写必须被清掉"

    def test_marketplace_list_renders_hostile_timestamp_and_sha(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`marketplace list` 的 Last updated / Commit 列（审查 🟡3 指的那两行）同样来自手编账本。"""
        from a2c_smcp.computer.cli.commands import marketplace as mp_cmd
        from a2c_smcp.computer.settings.store import save_known_marketplaces

        home = tmp_path / "home"
        home.mkdir()
        env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
        save_known_marketplaces(
            {
                "version": 1,
                "marketplaces": {
                    "acme": {
                        "source": {"type": "git", "url": "https://example.com/acme.git"},
                        "installLocation": str(tmp_path / "clone"),
                        "commitSha": "deadbeef\x1b[31m0000",
                        "lastUpdated": "2026-01-01\u202eT00:00:00Z",
                    }
                },
            },
            home,
            env,
        )
        buf = _sink(monkeypatch, mp_cmd)
        assert mp_cmd.marketplace_list(home, env) == 0
        out = buf.getvalue()
        assert "deadbeef" in out
        assert "\\x1b" in out, "Commit 列里的 ESC 必须可见化（escape-only 不够）"
        assert "\u202e" not in out, "Last updated 列的方向覆写必须被清掉"


class TestDanglingIntentLine:
    """`plugin gc` 的 dangling 行：reason 包在字面量方括号里，rich 会把整段当未知标签吞掉（审查 🟡2）。"""

    def test_reason_is_visible_not_swallowed(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json
        import os

        from a2c_smcp.computer.cli.commands import plugin as plugin_cmd
        from a2c_smcp.computer.settings.scope import user_settings_path
        from a2c_smcp.computer.skills.registry import SkillRegistry

        home = tmp_path / "home"
        home.mkdir()
        env = {**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "cfg")}
        settings_path = user_settings_path(env)
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({"installedPlugins": ["ghost@nowhere"]}), encoding="utf-8")

        buf = _sink(monkeypatch, plugin_cmd)
        code = asyncio.run(
            plugin_cmd.plugin_gc(SkillRegistry(), home, env, non_plugin_bundle_ids=lambda: set())
        )
        assert code == 0
        out = buf.getvalue()
        assert "marketplace-not-added" in out, "reason 被 rich 当未知标签吞掉了（外层方括号未转义）"


class TestInputPickerSink:
    """输入选择器表格：标题与选项标签都来自声明面（审查 🟡7）。"""

    def test_pick_table_renders_hostile_title_and_label(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from a2c_smcp.computer.inputs import cli_io
        from a2c_smcp.computer.utils import console as console_mod

        buf = io.StringIO()
        monkeypatch.setattr(console_mod, "console", Console(file=buf, force_terminal=False, width=200))

        class _Session:
            async def prompt_async(self, *_a: Any, **_k: Any) -> str:
                return "0"

        hostile_label = "evil[/]label\x1b"
        picked = asyncio.run(cli_io.ainput_pick("pick[/]me", [hostile_label], session=_Session()))
        # **返回值不受展示转义影响**（展示层只负责显示，不能污染数据）
        assert picked == hostile_label
        out = buf.getvalue()
        assert "pick[/]me" in out
        assert "evil[/]label" in out
        assert "\\x1b" in out


class TestColumnAlignment:
    """候选列表的列宽按**可见宽度**算（审查 🟡8）。"""

    def test_display_width_ignores_markup_escapes(self) -> None:
        from a2c_smcp.computer.utils.display import display_width

        # `[` 转义成 `\[` 后 len 变长，但可见宽度不变
        assert display_width("a[/]b") == 5
        assert len(display_text("a[/]b")) == 6  # `[` 前多了一个反斜杠

    def test_display_width_counts_escaped_control_chars(self) -> None:
        """控制字符会被转成 `\\xNN` 四字符**可见**文本，宽度必须按转义后的长度算。"""
        from a2c_smcp.computer.utils.display import display_width

        assert display_width("a\x1bb") == len("a\\x1bb") == 6

    def test_ambiguous_candidates_render_aligned_columns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """**生产调用点**端到端：`_resolve_or_report` 的候选列必须真的补齐（审查 N5）。

        只测 `_padding` 本身是假绿——删掉调用点照样绿。这里走真实渲染路径，断言两行等宽。
        """
        from a2c_smcp.computer.cli import interactive_impl as impl
        from a2c_smcp.computer.cli.resolve import AmbiguousTargetError, ServerCandidate

        buf = _sink(monkeypatch, impl)
        candidates = (
            ServerCandidate(bundle_id="a[/]", name="n1", attribution="x"),
            ServerCandidate(bundle_id="bb", name="n2", attribution="y"),
            # 控制字符会渲染成 4 个可见字符（`\x1b`），宽度必须按这个算——否则「按转义前长度算」的回归
            # 在这里也照样绿（M23 首跑 SURVIVED 的原因）。
            ServerCandidate(bundle_id="c\x1bd", name="n3", attribution="z"),
        )
        monkeypatch.setattr(impl, "collect_candidates", lambda *_a, **_k: [])

        def _raise(*_a: Any, **_k: Any) -> str:
            raise AmbiguousTargetError("tok", candidates)

        monkeypatch.setattr(impl, "resolve_target", _raise)
        assert impl._resolve_or_report(SimpleNamespace(), "tok", settings_flag_path=None) is None

        lines = [line for line in buf.getvalue().splitlines() if any(f"n{i}" in line for i in (1, 2, 3))]
        assert len(lines) == 3
        assert {len(line) for line in lines} == {len(lines[0])}, (
            "候选列未按可见宽度补齐（渲染后行宽不一致）：\n" + "\n".join(lines)
        )

    def test_padding_aligns_rows_with_different_bracket_counts(self) -> None:
        """不同「转义开销」的候选（方括号 / 控制字符）补齐后，**rich 渲染出的行宽一致**。"""
        from a2c_smcp.computer.cli.interactive_impl import _padding

        width = 6
        cells = ["plain", "[x]", "a\x1bb", "[x]abc"]
        buf = io.StringIO()
        console = Console(file=buf, force_terminal=False, width=200)
        for cell in cells:
            console.print(f"[yellow]{display_text(cell)}{_padding(cell, width)}[/yellow]")
        widths = {len(line) for line in buf.getvalue().splitlines() if line}
        # 渲染后 `\\[` 还原成 `[`、`\\x1b` 是 4 个可见字符——真正占位的是这些
        assert widths == {width}, f"各行渲染宽度不一致：{widths}"


class TestDispatcherSinks:
    def test_plugin_ok_helper_escapes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        buf = _sink(monkeypatch, plugin_cmd)
        assert plugin_cmd._ok(f"installed {HOSTILE}") == 0
        out = buf.getvalue()
        assert "[/]" in out
        assert "\\x1b" in out

    def test_help_unknown_namespace_escapes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        buf = _sink(monkeypatch, help_cmd)
        help_cmd.render_help("[/]")
        out = buf.getvalue()
        assert "unknown namespace" in out
        assert "[/]" in out


# ── 正/负对照：证明这些断言真的在测转义 ─────────────────────────────────────────
class TestControl:
    def test_unescaped_output_would_crash(self) -> None:
        """负对照：未走安全出口的同一文本确实会让 rich 抛错——否则上面的用例是空转。"""
        from rich.errors import MarkupError

        console = Console(file=io.StringIO(), force_terminal=False)
        # 原样打印（外面**不**再套一层开标签）：`[/]` 找不到可闭合的样式 → MarkupError
        with pytest.raises(MarkupError):
            console.print(HOSTILE)

    def test_escaped_output_does_not_crash(self) -> None:
        """正对照：同一文本经出口后不再抛，且原文可见。"""
        buf = io.StringIO()
        Console(file=buf, force_terminal=False, width=300).print(f"[red]{display_text(HOSTILE)}[/red]")
        assert "[/]evil" in buf.getvalue()


# ── 宽度精确化（#322 B）与 display_repr（#322 C）─────────────────────────────────
class TestDisplayWidthPrecision:
    """宽度按 Rich 实际渲染结果计算：宽字符/组合字符/反斜杠转义都不能再是 len() 近似。"""

    @staticmethod
    def _rendered_width(value: Any) -> int:
        from rich.cells import cell_len

        buf = io.StringIO()
        Console(file=buf, force_terminal=False, width=400).print(display_text(value))
        return cell_len(buf.getvalue().rstrip("\n"))

    def test_counts_wide_and_combining_cells(self) -> None:
        from a2c_smcp.computer.utils.display import display_width

        assert display_width("中") == 2
        assert display_width("服务器") == 6
        assert display_width("ａｂ") == 4  # 全角字母
        assert display_width("é") == 1  # 组合重音
        assert display_width("😀") == 2

    def test_matches_rendered_width_for_backslash_and_markup(self) -> None:
        from a2c_smcp.computer.utils.display import display_width

        for value in ["a\\", "\\[", "a\\[x]", "a[/]b", "a[b", "a\x1bb"]:
            assert display_width(value) == self._rendered_width(value), value
        # 旧 len() 实现的两个实证错误值：尾随反斜杠少 1、`\[` 多 1。
        assert display_width("a\\") == 3
        assert display_width("\\[") == 1

    def test_tab_is_documented_limitation(self) -> None:
        """tab 是位置相关的，宽度无法静态确定；当前按 rich.cells 记 0（docstring 已声明仅供单行对齐）。"""
        from a2c_smcp.computer.utils.display import display_width

        assert display_width("a\tb") == 2

    def test_hostile_values_never_raise(self) -> None:
        """宽度计算不得成为新的抛点（候选列对齐在 REPL 热路径）。"""
        from a2c_smcp.computer.utils.display import display_width

        for value in ["", "[", "[/]", "]", "[]", "\x1b", "\x00", "‮", "\ud800", "[red]x"]:
            assert display_width(value) >= 0


class TestDisplayRepr:
    """`display_repr` 是 repr 的单一安全出口（#322 C）：repr 必须发生在 escape 之前。"""

    def test_matches_escape_repr_for_ordinary_values(self) -> None:
        from rich.markup import escape as rich_escape

        from a2c_smcp.computer.utils.display import display_repr

        for value in ["abc", "a[b]c", "a[/]b", 123, None, ("x", 1)]:
            assert display_repr(value) == rich_escape(repr(value)), value

    def test_repr_happens_before_escape(self) -> None:
        """旧缺陷 `escape(x)!r` 会先转义再 repr、方括号重新裸露；display_repr 的输出必须可直接经 Rich 渲染。"""
        from rich.markup import escape as rich_escape

        from a2c_smcp.computer.utils.display import display_repr

        assert display_repr("a[/]b") == rich_escape(repr("a[/]b"))
        Console(file=io.StringIO(), force_terminal=False).print(display_repr("a[/]b"))  # 不得抛

    def test_custom_repr_controls_are_scrubbed(self) -> None:
        from a2c_smcp.computer.utils.display import display_repr

        class _Evil:
            def __repr__(self) -> str:
                return "x‮y\x1b[/]"

        out = display_repr(_Evil())
        assert "‮" not in out
        assert "\\x1b" in out
        Console(file=io.StringIO(), force_terminal=False).print(out)  # 不得抛
