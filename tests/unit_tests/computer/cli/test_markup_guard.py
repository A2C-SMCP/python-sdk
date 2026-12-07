# -*- coding: utf-8 -*-
"""CLI 展示面 markup 安全守卫（#310）/ Static guard: every CLI print sink must escape.

`rich.Console` 默认 ``markup=True``：#295 / #304 已证明手编 ``evil[/]a`` 会让 rich 抛 ``MarkupError``，
非 REPL 路径直接 traceback、REPL 路径被顶层兜底吞成「执行失败」。本守卫用 AST 枚举
``a2c_smcp/computer/cli/`` 下的**全部 markup 通道**，任何未经安全出口的动态插值即判失败——新增一个
裸插值打印点，这里就转红。

覆盖的 markup 通道（前四类均已实测会解析 markup）：

1. ``console.print(...)`` / ``console_err.print(...)`` / ``print(...)``
2. ``Table.add_row(...)`` 的单元格（单元格字符串按 markup 解析）
3. ``Table.add_column(...)`` 的列标题 / ``Table(title= | caption= | footer=)``
4. ``Panel(<body>, ...)`` 正文
5. ``console.print(<只由 Table(...) 赋值的变量>)`` —— 对象而非字符串，跳过（单元格由上面几条覆盖）

判据：只有下列表达式算安全——

- 字面常量（``ast.Constant``）
- 包了安全出口的调用：``escape(...)`` / ``display_text(...)`` / ``display_exception(...)``
  （以及唯一返回已转义文本的本地 helper ``_server_name_for_display``）
- 纯计数调用：``len(...)`` / ``int(...)`` / ``float(...)`` / ``ord(...)``
- 两个分支都安全的 ``IfExp``（如固定的 ``'✓' if enabled else '—'``）
- **无** ``!r`` / ``!s`` 转换的插值——``f"{escape(x)!r}"`` 不安全：``escape`` 先产出 ``x\\[/\\]``，
  ``!r`` 再把整串 repr（加引号、转义反斜杠），方括号重新裸露

**``repr()`` / ``str()`` 不在白名单**——它们不改变字符串内容，``console.print(repr("[/]"))`` 实测同样抛
``MarkupError``；``exception_text()`` 单独出现也不在白名单（它只脱敏、不转义 markup）。

逃生口：语句所在源码行（含多行语句跨度）**或紧邻其上一行**出现 ``# markup-safe: <理由>`` 注释。只允许用在
**可静态论证**的固定常量上（枚举值 / 模块内字面量映射 / 固定列名元组）；动态文本一律走安全出口，不许用
注释豁免。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest

#: 合成夹具的导入头：安全出口按导入来源判定，缺了它 `escape(...)` 不算安全（这正是防 `html.escape` 的机制）。
_SYNTHETIC_IMPORTS = (
    "from rich.markup import escape\n"
    "from a2c_smcp.computer.utils.display import display_exception, display_text\n"
)

REPO_ROOT = Path(__file__).resolve().parents[4]
CLI_ROOT = REPO_ROOT / "a2c_smcp" / "computer" / "cli"
#: 展示面不止 ``cli/``：输入选择器（pick 表格）在启动期由 resolver 调用，同属 CLI 通道，
#: 且其文案/标签来自声明面（``mcp.json`` / plugin），必须一并纳入扫描（审查 🔴2）。
SCAN_ROOTS = (CLI_ROOT, REPO_ROOT / "a2c_smcp" / "computer" / "inputs" / "cli_io.py")

#: 安全出口：返回值已可安全嵌入 Rich markup。**按导入来源判定**（见 :func:`_safe_imported_names`）：
#: 仅凭调用名放行会让 ``html.escape`` / 任意 ``x.escape`` 被误判成 rich 转义。
SAFE_IMPORT_SOURCES: dict[str, frozenset[str]] = {
    "rich.markup": frozenset({"escape"}),
    "a2c_smcp.computer.utils.display": frozenset({"display_text", "display_exception"}),
    "a2c_smcp.computer.cli.utils": frozenset({"display_text", "display_exception"}),
}

#: 本仓内自证的「返回已转义文本」helper。放行条件：函数定义在**同文件**、且函数体里出现
#: 安全出口调用（见 :func:`_verified_local_helpers`）——只按名字信任会让同名改写绕过守卫。
SAFE_LOCAL_HELPERS = frozenset({"_server_name_for_display", "_padding"})

#: 自证 helper 的**函数体**里必须出现下列调用之一（``display_width`` 只产出 int，视同安全）。
VERIFIED_HELPER_CALLS = frozenset({"escape", "display_text", "display_exception", "display_width"})


def _verified_local_helpers(tree: ast.AST) -> frozenset[str]:
    """筛出「定义在本文件、且函数体确实调用了安全出口」的本地 helper 名。

    只看名字不够：把同名函数改写成直接返回原始值，守卫会继续放行。判定用 **AST 调用节点**并跳过
    docstring——源码段/字符串里出现 ``escape(`` 只是说明文字，不代表实现（审查 N3）。
    """
    verified: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name not in SAFE_LOCAL_HELPERS:
            continue
        body = list(node.body)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]  # 跳过 docstring
        calls = {_call_name(sub) for stmt in body for sub in ast.walk(stmt) if isinstance(sub, ast.Call)}
        if calls & VERIFIED_HELPER_CALLS:
            verified.add(node.name)
    return frozenset(verified)


#: 纯数值调用：结果只能是数字，不含 markup 字符。
SAFE_COUNT_CALLS = frozenset({"len", "int", "float", "ord"})

#: 打印对象而非字符串的构造器：由各自的单元格/正文规则分别检查。
OBJECT_SINKS = frozenset({"Table", "Panel"})

#: 逃生口标记：同一条语句的源码行里出现即视为已人工论证。
MARKUP_SAFE_MARKER = "# markup-safe"


@dataclass(frozen=True)
class Violation:
    """一处未收口的动态插值 / One unescaped dynamic interpolation."""

    path: str
    lineno: int
    sink: str
    expr: str

    def __str__(self) -> str:
        return f"{self.path}:{self.lineno} [{self.sink}] {self.expr}"


def _call_name(node: ast.Call) -> str | None:
    """取调用名（``console.print`` → ``print``；``escape`` → ``escape``）。"""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_safe_expr(node: ast.expr, safe_names: frozenset[str]) -> bool:
    """表达式是否已可安全嵌入 markup（见模块 docstring 的白名单）。

    Args:
        node: 待判定表达式。
        safe_names: 本文件里**从安全来源导入**的名字集合（`escape` 必须来自 ``rich.markup``）。
    """
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.IfExp):
        return _is_safe_expr(node.body, safe_names) and _is_safe_expr(node.orelse, safe_names)
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in safe_names or func.id in SAFE_COUNT_CALLS
        # 限定形式只认 ``rich.markup.escape(...)``——`html.escape` / `obj.escape` 不算。
        return ast.unparse(func) in {"rich.markup.escape"}
    if isinstance(node, ast.JoinedStr):
        return all(
            _is_safe_expr(v.value, safe_names) if isinstance(v, ast.FormattedValue) else True for v in node.values
        )
    return False


def _safe_imported_names(tree: ast.AST) -> frozenset[str]:
    """收集本文件从**安全来源**导入的名字（含 as 别名）/ Names imported from trusted escaping modules."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            allowed = SAFE_IMPORT_SOURCES.get(node.module or "", frozenset())
            for alias in node.names:
                if alias.name in allowed:
                    names.add(alias.asname or alias.name)
    return frozenset(names)


def _string_fragments(node: ast.expr) -> list[ast.expr | ast.FormattedValue]:
    """把一个 sink 参数的字符串片段拆成「不可再分的表达式」列表。

    f-string 的插值保留 ``FormattedValue`` 本体（而非其 ``.value``），这样 ``{pid!r}`` 能如实报告成
    ``repr(pid)``——``!r`` / ``!s`` 不防 markup，是本题的核心陷阱，报告里必须看得出来。
    """
    if isinstance(node, ast.JoinedStr):
        return list(node.values)
    return [node]


def _is_safe_fragment(node: ast.expr | ast.FormattedValue, safe_names: frozenset[str]) -> bool:
    """判定一个字符串片段是否可安全嵌入 markup（含 ``!r`` / ``!s`` 转换的陷阱）。

    ``f"{escape(x)!r}"`` 是**不安全**的：``escape`` 先产出 ``x\\[/\\]``，``!r`` 再把整串重新 repr
    （加引号、把反斜杠转义成 ``\\\\``），方括号重新裸露——``marketplace add`` 的 trust 落盘 WARN 行
    就踩过这个坑（#310 实测抛 ``MarkupError``）。因此带转换的插值一律按不安全处理，除非本体是字面量
    且渲染后不含括号。
    """
    if isinstance(node, ast.FormattedValue):
        if node.conversion != -1:  # -1 = 无转换（`!r` = ord("r")，`!s` = ord("s")）
            if not isinstance(node.value, ast.Constant):
                return False
            rendered = repr(node.value.value)
            return "[" not in rendered and "]" not in rendered
        return _is_safe_expr(node.value, safe_names)
    return isinstance(node, ast.Constant) or _is_safe_expr(node, safe_names)


def _display(node: ast.expr | ast.FormattedValue) -> str:
    """违规报告里的可读表达式（保留 ``!r`` / ``!s`` 转换语义）。"""
    if isinstance(node, ast.FormattedValue):
        inner = ast.unparse(node.value)
        if node.conversion == ord("r"):
            return f"repr({inner})"
        if node.conversion == ord("s"):
            return f"str({inner})"
        return inner
    return ast.unparse(node)


def _table_object_names(tree: ast.AST) -> set[str]:
    """模块内**只**被 ``Table(...)`` 赋值的局部名（``console.print(table)`` 不是字符串 sink）。

    只豁免「该名从未被赋过别的值」的变量——同名若还有其它赋值来源，静态无法证明它是 Table，仍按字符串处理。
    """
    from_table: set[str] = set()
    other: set[str] = set()

    def _record(target: ast.expr, value: ast.expr | None) -> None:
        if not isinstance(target, ast.Name):
            return
        if isinstance(value, ast.Call) and _call_name(value) == "Table":
            from_table.add(target.id)
        elif value is not None:
            other.add(target.id)

    params: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                _record(tgt, node.value)
        elif isinstance(node, ast.AnnAssign):
            _record(node.target, node.value)
        elif isinstance(node, ast.arg):
            # 形参可以接住任意字符串（`def show(table)`），不能按同名赋值的类型豁免。
            params.add(node.arg)
    return from_table - other - params


def _line_has_marker(lines: list[str], node: ast.AST) -> bool:
    """语句跨度内（或紧邻其上一行）是否带 ``# markup-safe`` 逃生口。

    允许「上一行」是为了能写成独立的说明注释；只认**紧邻**那一行——中间隔了别的语句就不算，
    避免一处豁免顺带放行相邻打印点。
    """
    start = getattr(node, "lineno", 0)
    end = getattr(node, "end_lineno", start) or start
    # 紧邻上一行只认**纯注释行**：上一语句行尾的 trailing marker 不得顺手放行下一条语句。
    if start >= 2 and lines[start - 2].lstrip().startswith("#") and MARKUP_SAFE_MARKER in lines[start - 2]:
        return True
    return any(MARKUP_SAFE_MARKER in line for line in lines[start - 1 : end])


def _sink_arguments(node: ast.Call) -> list[tuple[str, ast.expr]]:
    """识别调用属于哪类 markup 通道，返回 (通道名, 待检查表达式) 列表。"""
    name = _call_name(node)
    out: list[tuple[str, ast.expr]] = []
    if name == "print" and isinstance(node.func, ast.Attribute | ast.Name):
        out.extend(("print", arg) for arg in node.args)
    elif name == "log" and isinstance(node.func, ast.Attribute):
        # rich Console.log 与 print 同走 markup 解析（当前未使用，留作未来防线）。
        out.extend(("console.log", arg) for arg in node.args)
    elif name == "add_row":
        out.extend(("Table.add_row", arg) for arg in node.args)
    elif name == "add_column":
        # 列标题（首个位置参数 = header）与 footer 都按 markup 渲染（header 已实测抛 MarkupError）。
        if node.args:
            out.append(("Table.add_column", node.args[0]))
        out.extend(
            (f"Table.add_column.{kw.arg}", kw.value) for kw in node.keywords if kw.arg in {"header", "footer"}
        )
    elif name == "Table":
        out.extend(
            (f"Table.{kw.arg}", kw.value) for kw in node.keywords if kw.arg in {"title", "caption", "footer"}
        )
    elif name == "Panel":
        if node.args:
            out.append(("Panel.body", node.args[0]))
        # 标题/副标题同样走 markup（两者均已实测抛 MarkupError）。
        out.extend(("Panel.title", kw.value) for kw in node.keywords if kw.arg == "title")
        out.extend(("Panel.subtitle", kw.value) for kw in node.keywords if kw.arg == "subtitle")
    return out


def find_violations(*roots: Path) -> list[Violation]:
    """扫描 ``roots``（目录或单文件）下所有 .py，返回未收口的插值清单（按文件/行号排序）。"""
    violations: list[Violation] = []
    paths: list[Path] = []
    for root in roots:
        paths.extend(sorted(root.rglob("*.py")) if root.is_dir() else [root])
    for path in sorted(paths):
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        tree = ast.parse(source, filename=str(path))
        rel = str(path.relative_to(REPO_ROOT)) if path.is_relative_to(REPO_ROOT) else str(path)
        table_names = _table_object_names(tree)
        # 安全名字 = 从安全来源导入的名字 + 本文件自证过的 helper。
        safe_names = _safe_imported_names(tree) | _verified_local_helpers(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                # ``table.title = f"...{x}"`` 也是 markup 通道（Table 标题在渲染时解析）。
                for target in node.targets:
                    if isinstance(target, ast.Attribute) and target.attr in {"title", "caption", "footer"}:
                        _check_assignment(node.value, f"Table.{target.attr}.assign", node, lines, rel, violations, safe_names)
                continue
            if not isinstance(node, ast.Call):
                continue
            for sink, arg in _sink_arguments(node):
                _check_argument(arg, sink, node, lines, rel, violations, safe_names, table_names)
    return violations


def _check_assignment(
    value: ast.expr,
    sink: str,
    statement: ast.AST,
    lines: list[str],
    rel: str,
    violations: list[Violation],
    safe_names: frozenset[str],
) -> None:
    """检查 ``table.title = <expr>`` 这类属性赋值。"""
    for fragment in _string_fragments(value):
        if isinstance(fragment, ast.Constant):
            continue
        if _is_safe_fragment(fragment, safe_names):
            continue
        if _line_has_marker(lines, statement):
            continue
        violations.append(Violation(rel, statement.lineno, sink, _display(fragment)))  # type: ignore[attr-defined]


def _check_argument(
    arg: ast.expr,
    sink: str,
    node: ast.Call,
    lines: list[str],
    rel: str,
    violations: list[Violation],
    safe_names: frozenset[str],
    table_names: set[str],
) -> None:
    """检查一个调用实参。"""
    if isinstance(arg, ast.Starred):
        # ``add_row(*row)``：静态无法证明逐格已转义。
        if not _line_has_marker(lines, node):
            violations.append(Violation(rel, node.lineno, sink, ast.unparse(arg)))
        return
    if isinstance(arg, ast.Call) and _call_name(arg) in OBJECT_SINKS:
        return  # 对象构造：其单元格/正文由该构造器自己的规则检查
    if isinstance(arg, ast.Name) and arg.id in table_names:
        return  # 只由 Table(...) 赋值的对象：单元格已由 add_row 规则检查
    for fragment in _string_fragments(arg):
        if isinstance(fragment, ast.Constant):
            continue
        if _is_safe_fragment(fragment, safe_names):
            continue
        if _line_has_marker(lines, node):
            continue
        violations.append(Violation(rel, node.lineno, sink, _display(fragment)))


class TestMarkupGuard:
    """CLI 打印点的 markup 安全回归锁。"""

    def test_all_cli_print_sinks_are_escape_safe(self) -> None:
        violations = find_violations(*SCAN_ROOTS)
        assert not violations, (
            "以下 CLI 打印点含**未经安全出口**的动态插值，可被 `[/]` 等文本触发 rich `MarkupError`（#310）：\n"
            + "\n".join(f"  {v}" for v in violations)
            + "\n\n修法：动态文本包 `display_text(...)`，异常包 `display_exception(...)`。\n"
            "`repr()` / `str()` **不防 markup**；`exception_text()` 只脱敏、不转义，不能单独使用。\n"
            "确实可静态论证为固定常量的，在语句行加 `# markup-safe: <理由>`。"
        )

    def test_guard_scans_real_surface(self) -> None:
        """正对照：扫描面非空，且确实覆盖到已知打印点（防「扫描器走空导致假绿」）。"""
        files = sorted(p for root in SCAN_ROOTS for p in (root.rglob("*.py") if root.is_dir() else [root]))
        assert len(files) >= 10, f"扫描面异常：只找到 {len(files)} 个 CLI 模块"

        prints = 0
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and _call_name(node) == "print":
                    prints += 1
        assert prints >= 50, f"扫描面异常：只识别出 {prints} 个 print 调用（预期远超 50）"


class TestSingleExitBodies:
    """单一出口**函数体**的回归锁。

    整条收口建立在两个 helper 与 REPL 兜底上：调用点全部改成 `display_text(...)` 之后，若有人把 helper
    内部的 `escape` / `exception_text` 拿掉，所有调用点会**静默**退化——AST 守卫只看调用点，看不到函数体。
    这几个静态断言把「出口真的在转义」钉住（变异 M1/M3/M8 由此可被杀死）。

    **只取目标函数自己的源码段**（`ast.get_source_segment`）：同模块/同文件别处也有同名调用，全文
    substring 断言会被无关代码满足，等于没测。
    """

    _DISPLAY = REPO_ROOT / "a2c_smcp" / "computer" / "utils" / "display.py"
    _INTERACTIVE = CLI_ROOT / "interactive_impl.py"

    @staticmethod
    def _function_source(path: Path, name: str) -> str:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return ast.get_source_segment(source, node) or ""
        raise AssertionError(f"{path.name} 里找不到函数 {name!r}")

    def test_display_text_body_keeps_both_steps(self) -> None:
        body = self._function_source(self._DISPLAY, "display_text")
        assert "_scrub_spoofing_chars(str(value))" in body, (
            "`display_text` 必须先清掉方向覆写 / 零宽（Cf、Zl、Zp）：`safe\u202eevil` 会把终端后半行倒序显示。"
        )
        assert "return escape(_escape_controls_keep_whitespace(text))" in body, (
            "`display_text` 必须同时做 markup 转义与**控制字符可见化**：只 `escape` 会放过 `\\x1b` / `\\x00`，"
            "只 `escape_unsafe_chars` 会让 `[/]` 直接抛 `MarkupError`。"
        )

    def test_display_exception_body_keeps_three_steps(self) -> None:
        body = self._function_source(self._DISPLAY, "display_exception")
        assert "escape(_scrub_spoofing_chars(exception_text(exc)))" in body, (
            "`display_exception` 必须：`exception_text` 脱敏（否则回显 pydantic `input_value`，#289 🔴 回归）"
            " + `_scrub_spoofing_chars` 清方向覆写（`exception_text` 只处理 Cc/Cs）"
            " + `escape` 中和 markup（否则恶意文本抛 `MarkupError`）。三者缺一即退化。"
        )

    def test_repl_failure_line_keeps_redaction_and_escape(self) -> None:
        body = self._function_source(self._INTERACTIVE, "_repl_failure_line")
        assert "display_exception(exc)" in body, (
            "REPL 分发兜底 `_repl_failure_line` 必须走单一出口 `display_exception`："
            "退回 `escape(str(exc))` 会回显 pydantic `input_value`（#289 🔴 回归），"
            "退回裸 `{exc}` / `exception_text` 则会让可控文本触发 `MarkupError`。"
        )


class TestGuardDetectsKnownBadShapes:
    """负对照：守卫必须抓住每一类已知违规形态（否则白名单形同虚设）。"""

    @pytest.mark.parametrize(
        ("snippet", "expected_fragment"),
        [
            # 裸变量插值
            ('console.print(f"[red]{e}[/red]")', "e"),
            # repr 伪装成安全（#310 实证：repr 不防 markup）
            ('console.print(f"[red]{pid!r}[/red]")', "repr(pid)"),
            # str() 伪装成安全
            ('console.print(f"[red]{str(value)}[/red]")', "str(value)"),
            # exception_text 只脱敏不转义
            ('console.print(f"[red]{exception_text(e)}[/red]")', "exception_text(e)"),
            # 表格单元格
            ('table.add_row(name, "x")', "name"),
            # 表格标题
            ('Table(title=f"Skill · {name}")', "name"),
            # Panel 正文
            ('Panel(f"ready {count}")', "count"),
            # repr 直接打印（非 f-string）
            ("console.print(repr(result))", "repr(result)"),
            # Table 标题属性赋值（渲染时同样解析 markup）
            ('table.title = f"Skill · {name}"', "name"),
            # console.log 与 print 同走 markup
            ('console.log(f"x {name}")', "name"),
            # 非 rich 的 escape 不算安全出口
            ('console.print(f"{html.escape(name)}")', "html.escape(name)"),
            # `escape(x)!r`：repr 在 escape 之后执行，方括号重新裸露（#310 实证的真缺陷形态）
            ('console.print(f"[red]{escape(name)!r}[/red]")', "repr(escape(name))"),
            # Panel 的标题 / 副标题
            ('Panel("body", title=f"x {name}")', "name"),
            ('Panel("body", subtitle=f"x {name}")', "name"),
            # 列 footer
            ('t.add_column("h", footer=f"x {name}")', "name"),
            # 本地 helper 只按名字信任是假阴：同名但体内不转义必须被抓到
            ('def _server_name_for_display(n):\n    return str(n)\n'
             'console.print(f"{_server_name_for_display(name)}")', "_server_name_for_display(name)"),
            # docstring 里出现 escape( 不代表实现（审查 N3：旧实现扫源码段会误信）
            ('def _server_name_for_display(n):\n    \"\"\"Mirrors escape(x) semantics.\"\"\"\n    return str(n)\n'
             'console.print(f"{_server_name_for_display(name)}")', "_server_name_for_display(name)"),
        ],
    )
    def test_known_bad_shape_is_flagged(self, tmp_path: Path, snippet: str, expected_fragment: str) -> None:
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet + "\n", encoding="utf-8")
        violations = find_violations(tmp_path)
        assert violations, f"守卫漏报：{snippet}"
        assert any(expected_fragment in v.expr for v in violations), (
            f"守卫没抓到预期片段 {expected_fragment!r}，实际：{[v.expr for v in violations]}"
        )

    @pytest.mark.parametrize(
        "snippet",
        [
            'console.print("[red]literal only[/red]")',
            'console.print(f"[red]{escape(name)}[/red]")',
            'console.print(f"[red]{display_text(name)}[/red]")',
            'console.print(f"[red]{display_exception(e)}[/red]")',
            'console.print(f"[green]{len(rows)} rows[/green]")',
            'table.add_row("static", escape(name))',
            'table.add_row("static", "✓" if enabled else "—")',
            'def _server_name_for_display(n):\n    return escape(repr(n))\n'
            'console.print(f"[dim]{_server_name_for_display(name)}[/dim]")',
            'console.print(f"[dim]{width}[/dim]")  # markup-safe: 固定宽度常量',
        ],
    )
    def test_safe_shape_is_not_flagged(self, tmp_path: Path, snippet: str) -> None:
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet + "\n", encoding="utf-8")
        violations = find_violations(tmp_path)
        assert not violations, f"守卫误报：{[str(v) for v in violations]}"
