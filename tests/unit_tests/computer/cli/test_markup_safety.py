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
