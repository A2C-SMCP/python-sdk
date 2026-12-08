# -*- coding: utf-8 -*-
"""CLI 展示面 markup 安全守卫（#310）/ Static guard: every CLI print sink must escape.

`rich.Console` 默认 ``markup=True``：#295 / #304 已证明手编 ``evil[/]a`` 会让 rich 抛 ``MarkupError``，
非 REPL 路径直接 traceback、REPL 路径被顶层兜底吞成「执行失败」。本守卫用 AST 枚举
``a2c_smcp/computer/cli/`` 下的**全部 markup 通道**，任何未经安全出口的动态插值即判失败——新增一个
裸插值打印点，这里就转红。

覆盖的 markup 通道（前七类均已实测会解析 markup）：

1. ``console.print(...)`` / ``console_err.print(...)`` / ``print(...)``
2. ``Table.add_row(...)`` 的单元格（单元格字符串按 markup 解析）
3. ``Table.add_column(...)`` 的列标题 / ``Table(title= | caption= | footer=)``
4. ``Panel(<body>, ...)`` 正文
5. ``console.rule(title)`` / ``console.status(...)`` / ``console.input(prompt)`` —— 实测同样抛
   ``MarkupError``（#322；当前无生产调用点，留作未来防线）
6. ``console.print(<只由 Table(...) 赋值的变量>)`` —— 对象而非字符串，跳过（单元格由上面几条覆盖）

判据：只有下列表达式算安全——

- 字面常量（``ast.Constant``）
- 包了安全出口的调用：``escape(...)`` / ``display_text(...)`` / ``display_exception(...)`` /
  ``display_repr(...)``（以及唯一返回已转义文本的本地 helper ``_server_name_for_display``）
- 安全名**按词法作用域内最后一次绑定**判定：``from rich.markup import escape`` 之后再
  ``from html import escape``（或赋值 / def / 形参重绑定）即不再安全（#322；防同名重绑定假阴）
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
    "from a2c_smcp.computer.utils.display import display_exception, display_repr, display_text\n"
)

REPO_ROOT = Path(__file__).resolve().parents[4]
CLI_ROOT = REPO_ROOT / "a2c_smcp" / "computer" / "cli"
#: 展示面不止 ``cli/``：输入选择器（pick 表格）在启动期由 resolver 调用，同属 CLI 通道，
#: 且其文案/标签来自声明面（``mcp.json`` / plugin），必须一并纳入扫描（审查 🔴2）。
SCAN_ROOTS = (CLI_ROOT, REPO_ROOT / "a2c_smcp" / "computer" / "inputs" / "cli_io.py")

#: 安全出口：返回值已可安全嵌入 Rich markup。**按导入来源判定**（见 :func:`_safe_names_at`）：
#: 仅凭调用名放行会让 ``html.escape`` / 任意 ``x.escape`` 被误判成 rich 转义。
SAFE_IMPORT_SOURCES: dict[str, frozenset[str]] = {
    "rich.markup": frozenset({"escape"}),
    "a2c_smcp.computer.utils.display": frozenset(
        {"display_text", "display_exception", "display_repr", "display_width"}
    ),
    "a2c_smcp.computer.cli.utils": frozenset(
        {"display_text", "display_exception", "display_repr", "display_width"}
    ),
}

#: 本仓内自证的「返回已转义文本」helper。放行条件：函数定义在**同文件**、**每条 return 表达式整体
#: 安全**（见 :func:`_verified_local_helpers`）、且调用点最后一次绑定仍是该 def——只按名字信任会让同名
#: 改写 / 后续重绑定绕过守卫。
SAFE_LOCAL_HELPERS = frozenset({"_server_name_for_display", "_padding"})


class _ReturnCollector(ast.NodeVisitor):
    """收集 helper 自己的 ``return`` 语句（不进入嵌套函数 / lambda / 类体）。"""

    def __init__(self) -> None:
        self.returns: list[ast.Return] = []

    def visit_Return(self, node: ast.Return) -> None:
        self.returns.append(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """嵌套函数是另一段实现，不参与本 helper 的自证。"""

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """同上。"""

    def visit_Lambda(self, node: ast.Lambda) -> None:
        """同上。"""

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """同上。"""


#: 数值函数的白名单：只用于给 `_padding` 一类「空白串 × 数值」的补齐表达式建模。
_SAFE_NUMERIC_CALLS = frozenset({"max", "min", "abs", "int", "float", "round"})


def _numeric_parameter_names(node: ast.FunctionDef) -> frozenset[str]:
    """helper 里带 ``int``/``float`` 注解的形参名（数值表达式的可证明叶子）。"""
    names: set[str] = set()
    arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs, node.args.vararg, node.args.kwarg]
    for argument in arguments:
        if argument is None or argument.annotation is None:
            continue
        annotation = argument.annotation
        if isinstance(annotation, ast.Name) and annotation.id in {"int", "float"}:
            names.add(argument.arg)
    return frozenset(names)


def _is_numeric_expr(node: ast.expr, numeric_names: frozenset[str], safe_names: frozenset[str]) -> bool:
    """表达式是否只能产出数字（常量 / 数值形参 / 数值调用 / 数值运算）。

    ``display_width`` 视同数值出口，但必须**按绑定判定**：局部 `display_width = lambda x: x` 不得放行
    （#322 终审 🟡2）。
    """
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float)) and not isinstance(node.value, bool)
    if isinstance(node, ast.Name):
        return node.id in numeric_names
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return _is_numeric_expr(node.operand, numeric_names, safe_names)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod)):
        return _is_numeric_expr(node.left, numeric_names, safe_names) and _is_numeric_expr(
            node.right, numeric_names, safe_names
        )
    if isinstance(node, ast.IfExp):
        return _is_numeric_expr(node.body, numeric_names, safe_names) and _is_numeric_expr(
            node.orelse, numeric_names, safe_names
        )
    if isinstance(node, ast.Call):
        name = _call_name(node)
        if name == "display_width":
            return name in safe_names
        if name in _SAFE_NUMERIC_CALLS:
            return all(_is_numeric_expr(argument, numeric_names, safe_names) for argument in node.args)
    return False


def _is_whitespace_constant(node: ast.expr) -> bool:
    """字面空白串（`_padding` 只允许由空白乘数值生成补齐）。"""
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.strip() == ""


def _is_safe_padding_expr(node: ast.expr, numeric_names: frozenset[str], safe_names: frozenset[str]) -> bool:
    """``<空白字面量> * <数值表达式>``：`_padding` 的显式安全模型（其余 BinOp 一律不放行）。"""
    if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Mult):
        return False
    return (_is_whitespace_constant(node.left) and _is_numeric_expr(node.right, numeric_names, safe_names)) or (
        _is_whitespace_constant(node.right) and _is_numeric_expr(node.left, numeric_names, safe_names)
    )


def _return_is_verified(
    node: ast.Return,
    scopes: dict[int, dict[str, list[_Binding]]],
    parents: dict[int, ast.AST],
    numeric_names: frozenset[str],
) -> bool:
    """**整个 return 表达式**是否安全（而非「子树里出现过某个安全调用」）。

    ``display_repr(n) if ... else repr(n)`` / ``display_repr(n) + n`` 这类混合表达式必须判不安全
    （#322 终审 🟡2）。白名单与 sink 判定同源：复用 :func:`_is_safe_expr`；`_padding` 的
    ``" " * max(0, width - display_width(value))`` 用显式数值模型单独证明。
    """
    if node.value is None:
        return False
    safe_names = _safe_names_at(node, scopes, parents)
    return _is_safe_expr(node.value, safe_names) or _is_safe_padding_expr(node.value, numeric_names, safe_names)


def _verified_local_helpers(
    tree: ast.AST,
    scopes: dict[int, dict[str, list[_Binding]]],
    parents: dict[int, ast.AST],
) -> dict[str, tuple[int, int]]:
    """筛出「定义在本文件、且**每条 return 都整体安全**」的本地 helper（名字 → 定义位置）。

    只看名字或函数体出现过调用都不够：把同名函数改写成直接返回原始值、加一行无用的
    ``display_text(...)`` 再返回 repr、或写 ``safe(x) if cond else repr(x)``，守卫都不能继续放行
    （#322 终审 🟡2）。返回定义位置供调用点核对「最后一次绑定仍是这个 def」（#322 终审 🟡3）。
    """
    verified: dict[str, tuple[int, int]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name not in SAFE_LOCAL_HELPERS:
            continue
        collector = _ReturnCollector()
        for statement in node.body:
            collector.visit(statement)
        numeric_names = _numeric_parameter_names(node)
        if collector.returns and all(
            _return_is_verified(child, scopes, parents, numeric_names) for child in collector.returns
        ):
            verified[node.name] = (node.lineno, node.col_offset)
    return verified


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
        # 复用 `_is_safe_fragment`：`!r` / `!s` 转换会让先 escape 的文本重新裸露（#310 真缺陷形态，
        # #322 终审 🟡1）；只看 v.value 会把 `f"{escape(x)!r}"` 判成安全。
        return all(_is_safe_fragment(v, safe_names) for v in node.values)
    return False


_SCOPE_NODES = (
    ast.Module,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)
_COMPREHENSION_SCOPES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


@dataclass(frozen=True)
class _Binding:
    """一次名字绑定事件：源码位置 + 是否来自安全来源的 ``ImportFrom``。"""

    position: tuple[int, int]
    safe: bool


class _ScopeBindingCollector(ast.NodeVisitor):
    """收集**单个词法作用域**的名字绑定；不进入嵌套函数 / 类体（它们是独立作用域）。

    覆盖 ImportFrom / Import / 赋值 / def / class / 形参 / for / with / except / walrus / del / match；
    if/for/while/try/with 的语句体属于同一作用域。残余孔（本批不修）：try/except 回退导入按源码位置
    而非运行分支、``global``/``nonlocal``、``import rich.markup as m; m.escape()``、star import。
    """

    def __init__(self) -> None:
        self.bindings: dict[str, list[_Binding]] = {}

    def _bind(self, name: str, node: ast.AST, *, safe: bool = False) -> None:
        position = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
        self.bindings.setdefault(name, []).append(_Binding(position, safe))

    def _bind_target(self, target: ast.expr, node: ast.AST) -> None:
        if isinstance(target, ast.Name):
            self._bind(target.id, node)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._bind_target(element, node)
        elif isinstance(target, ast.Starred):
            self._bind_target(target.value, node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._bind(node.name, node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._bind(node.name, node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._bind(node.name, node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        """Lambda 形参绑定在它自己的作用域，不得泄进外层（#322 复审 🟡3 假阳）。"""

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        allowed = SAFE_IMPORT_SOURCES.get(node.module or "", frozenset()) if node.level == 0 else frozenset()
        for alias in node.names:
            self._bind(alias.asname or alias.name, node, safe=alias.name in allowed)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._bind(alias.asname or alias.name.split(".")[0], node)

    def visit_arg(self, node: ast.arg) -> None:
        self._bind(node.arg, node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._bind_target(target, node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        # 仅注解（``escape: str``）不创建绑定；有值才算重绑定（#322 复审 🟡3 假阳）。
        if node.value is not None:
            self._bind_target(node.target, node)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._bind_target(node.target, node)
        self.generic_visit(node)

    def _visit_for(self, node: ast.For | ast.AsyncFor) -> None:
        self._bind_target(node.target, node)
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        self._visit_for(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._visit_for(node)

    def _visit_with(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            if item.optional_vars is not None:
                self._bind_target(item.optional_vars, node)
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        self._visit_with(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._visit_with(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self._bind(node.name, node)
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._bind_target(node.target, node)
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:
        for target in node.targets:
            self._bind_target(target, node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name:
            self._bind(node.name, node)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name:
            self._bind(node.name, node)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest:
            self._bind(node.rest, node)
        self.generic_visit(node)


def _collect_scope_bindings(
    scope: ast.Module
    | ast.FunctionDef
    | ast.AsyncFunctionDef
    | ast.ClassDef
    | ast.Lambda
    | ast.ListComp
    | ast.SetComp
    | ast.DictComp
    | ast.GeneratorExp,
) -> dict[str, list[_Binding]]:
    """单作用域的绑定表（名字 → 按源码位置升序的绑定事件）。

    覆盖 Module / 函数 / 类体 / lambda / 推导式五类作用域：Lambda 形参与推导式目标只属于各自
    作用域（#322 复审 🟡3），否则会分别造成假阳 / 假阴。
    """
    collector = _ScopeBindingCollector()

    def bind_arguments(arguments: ast.arguments) -> None:
        all_arguments = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]
        for argument in all_arguments:
            if argument is not None:
                collector._bind(argument.arg, argument)

    if isinstance(scope, ast.Module):
        collector.visit(scope)
    elif isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        bind_arguments(scope.args)
        for statement in scope.body:
            collector.visit(statement)
    elif isinstance(scope, ast.Lambda):
        bind_arguments(scope.args)
        collector.visit(scope.body)
    elif isinstance(scope, ast.ClassDef):
        for statement in scope.body:
            collector.visit(statement)
    elif isinstance(scope, _COMPREHENSION_SCOPES):
        for generator in scope.generators:
            collector._bind_target(generator.target, generator)
    for events in collector.bindings.values():
        events.sort(key=lambda binding: binding.position)
    return collector.bindings


def _parent_map(tree: ast.AST) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    return parents


def _scope_chain(
    node: ast.AST,
    scopes: dict[int, dict[str, list[_Binding]]],
    parents: dict[int, ast.AST],
) -> list[ast.AST]:
    """调用点的词法作用域链（由内向外）。

    类体作用域**只对直接位于该 class body 的代码可见**：方法 / 嵌套函数 / 嵌套类 / 推导式都看不到
    外层类体名（Python 语义：``class C: x = 1; def m(): return x`` 与 ``class A: x=1; class B: y=x``
    都是 NameError）。因此链上**非最内层**的 ClassDef 一律跳过（#322 终审 🟡4）。
    """
    chain: list[ast.AST] = []
    current = parents.get(id(node))
    while current is not None:
        if id(current) in scopes:
            if isinstance(current, ast.ClassDef) and chain:
                pass  # 不是直接位于该 class body（中间隔了函数/类/推导式）→ 类体名不可见
            else:
                chain.append(current)
        current = parents.get(id(current))
    return chain


def _last_visible_binding(
    name: str,
    node: ast.AST,
    scopes: dict[int, dict[str, list[_Binding]]],
    parents: dict[int, ast.AST],
) -> _Binding | None:
    """名字在调用点的**最后一次可见绑定**：本作用域看调用位置之前，外层取最后一次（保守）。"""
    chain = _scope_chain(node, scopes, parents)
    position = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
    for index, scope in enumerate(chain):
        events = scopes[id(scope)].get(name)
        if not events:
            continue
        if index == 0:
            visible = [binding for binding in events if binding.position <= position]
            return visible[-1] if visible else None
        return events[-1]  # 调用时机未知：外层按最后一次绑定保守判定
    return None


def _safe_names_at(
    node: ast.AST,
    scopes: dict[int, dict[str, list[_Binding]]],
    parents: dict[int, ast.AST],
) -> frozenset[str]:
    """调用点可见、且**最后一次绑定**来自安全 import 的名字（按词法作用域链）。"""
    chain = _scope_chain(node, scopes, parents)
    if not chain:
        return frozenset()
    names: set[str] = set()
    for scope in chain:
        names.update(scopes[id(scope)])
    safe = set()
    for name in names:
        binding = _last_visible_binding(name, node, scopes, parents)
        if binding is not None and binding.safe:
            safe.add(name)
    return frozenset(safe)


def _verified_helpers_at(
    node: ast.AST,
    verified: dict[str, tuple[int, int]],
    scopes: dict[int, dict[str, list[_Binding]]],
    parents: dict[int, ast.AST],
) -> frozenset[str]:
    """已自证 helper 中，**调用点的最后一次绑定仍是那个 FunctionDef** 的名字（#322 终审 🟡3）。

    防止「定义安全 helper 后再 ``_server_name_for_display = lambda n: n``」被无条件放行。
    """
    helpers = set()
    for name, definition in verified.items():
        binding = _last_visible_binding(name, node, scopes, parents)
        if binding is not None and binding.position == definition:
            helpers.add(name)
    return frozenset(helpers)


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


#: Console 的 markup 字符串参数：方法名 → 关键字参数名（首个位置参数同名）。
_CONSOLE_TEXT_METHODS = {"rule": "title", "status": "status", "input": "prompt"}


def _console_text_arguments(node: ast.Call, keyword: str) -> list[ast.expr]:
    """Console 方法的待检查实参：首个位置参数 + 同名关键字（如 ``title=`` / ``prompt=``）。"""
    arguments = list(node.args[:1])
    arguments.extend(item.value for item in node.keywords if item.arg == keyword)
    return arguments


def _sink_arguments(node: ast.Call) -> list[tuple[str, ast.expr]]:
    """识别调用属于哪类 markup 通道，返回 (通道名, 待检查表达式) 列表。"""
    name = _call_name(node)
    out: list[tuple[str, ast.expr]] = []
    if name == "print" and isinstance(node.func, ast.Attribute | ast.Name):
        out.extend(("print", arg) for arg in node.args)
    elif name == "log" and isinstance(node.func, ast.Attribute):
        # rich Console.log 与 print 同走 markup 解析（当前未使用，留作未来防线）。
        out.extend(("console.log", arg) for arg in node.args)
    elif name in _CONSOLE_TEXT_METHODS and isinstance(node.func, ast.Attribute):
        # Console.rule / status / input 的字符串参数同走 markup 解析（#322 实测均抛 MarkupError）。
        # 仅认 Attribute 接收者：builtin ``input()`` 不是 markup 通道。
        out.extend((f"console.{name}", arg) for arg in _console_text_arguments(node, _CONSOLE_TEXT_METHODS[name]))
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
        parents = _parent_map(tree)
        scopes = {
            id(scope): _collect_scope_bindings(scope) for scope in ast.walk(tree) if isinstance(scope, _SCOPE_NODES)
        }
        verified = _verified_local_helpers(tree, scopes, parents)
        for node in ast.walk(tree):
            # 安全名字 = 该调用点词法可见、且最后绑定来自安全 import 的名字 + 本文件自证过的 helper。
            safe_names = _safe_names_at(node, scopes, parents) | _verified_helpers_at(node, verified, scopes, parents)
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

    def test_display_repr_body_keeps_repr_before_escape(self) -> None:
        """只看 ``return`` 表达式——源码段/ docstring 里出现同名字面量不代表实现（#310 N3 同型教训）。"""
        tree = ast.parse(self._DISPLAY.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "display_repr":
                returns = [child for child in ast.walk(node) if isinstance(child, ast.Return)]
                break
        else:  # pragma: no cover - 函数缺失
            raise AssertionError("display.py 里找不到函数 display_repr")
        assert returns and returns[-1].value is not None, "`display_repr` 必须 return display_text(repr(value))"
        assert ast.unparse(returns[-1].value) == "display_text(repr(value))", (
            "`display_repr` 必须**先 repr 再 escape**（delegate 到 `display_text`）："
            "`repr(display_text(x))` / `escape(x)!r` 都会让方括号重新裸露（#310 真缺陷形态）。"
        )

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
            # 函数体内同名重绑定：helper 自证必须看绑定来源（#322 复审 🟡2）
            ('def _server_name_for_display(n):\n    escape = html_escape\n    return escape(repr(n))\n'
             'console.print(f"{_server_name_for_display(name)}")', "_server_name_for_display(name)"),
            # 安全调用不在 return 子树内：不能让无关的安全调用给 helper 背书（#322 复审 🟡2）
            ('def _server_name_for_display(n):\n    display_text("x")\n    return repr(n)\n'
             'console.print(f"{_server_name_for_display(name)}")', "_server_name_for_display(name)"),
            # 整个 return 表达式必须安全：混合分支不得因一个安全调用而放行（#322 终审 🟡2）
            ('def _server_name_for_display(n):\n    return display_repr(n) if n.isascii() else repr(n)\n'
             'console.print(f"{_server_name_for_display(name)}")', "_server_name_for_display(name)"),
            ('def _server_name_for_display(n):\n    return display_repr(n) + n\n'
             'console.print(f"{_server_name_for_display(name)}")', "_server_name_for_display(name)"),
            # 已自证 helper 被后续重绑定：调用点最后绑定不再是那个 def（#322 终审 🟡3）
            ('def _server_name_for_display(n):\n    return display_repr(n)\n'
             '_server_name_for_display = lambda n: n\n'
             'console.print(f"{_server_name_for_display(name)}")', "_server_name_for_display(name)"),
            # f-string 的 !r 转换：escape 之后再 repr，方括号重新裸露（#310 真缺陷形态，#322 终审 🟡1）
            ('def _server_name_for_display(n):\n    return f"{display_repr(n)!r}"\n'
             'console.print(f"{_server_name_for_display(name)}")', "_server_name_for_display(name)"),
            ('def _server_name_for_display(n):\n    return f"{escape(n)!r}"\n'
             'console.print(f"{_server_name_for_display(name)}")', "_server_name_for_display(name)"),
            # display_width 被局部遮蔽：padding 数值模型必须按绑定判定（#322 终审 🟡2）
            ('def _padding(value, width):\n    display_width = lambda x: x\n    return " " * display_width(value)\n'
             'console.print(f"[x]{_padding(name, 5)}[/x]")', "_padding(name, 5)"),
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


class TestGuardAdditionalMarkupChannels:
    """``console.rule`` / ``status`` / ``input`` 同走 markup 解析（#322 A）。"""

    @pytest.mark.parametrize(
        "snippet",
        [
            'console.rule(f"x {name}")',
            'console.rule(title=f"x {name}")',
            'console.status(f"x {name}")',
            'console.status(status=f"x {name}")',
            'console.input(f"x {name}")',
            'console.input(prompt=f"x {name}")',
        ],
    )
    def test_rule_status_input_sinks_are_flagged(self, tmp_path: Path, snippet: str) -> None:
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet + "\n", encoding="utf-8")
        violations = find_violations(tmp_path)
        assert violations, f"守卫漏报：{snippet}"
        assert any("name" in v.expr for v in violations), [v.expr for v in violations]

    @pytest.mark.parametrize(
        "snippet",
        [
            'console.rule(display_text(name))',
            'console.rule(title=display_repr(name))',
            'console.status(f"[green]{display_text(name)}[/green]")',
            'console.input(display_repr(name))',
            'console.input(prompt="static")',
        ],
    )
    def test_rule_status_input_safe_forms_pass(self, tmp_path: Path, snippet: str) -> None:
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet + "\n", encoding="utf-8")
        violations = find_violations(tmp_path)
        assert not violations, f"守卫误报：{[str(v) for v in violations]}"


class TestGuardImportRebinding:
    """安全出口按**词法作用域内最后一次绑定**判定（#322 A2/A3）。"""

    @pytest.mark.parametrize(
        "snippet",
        [
            # 同名后续重绑定：rich.escape 之后再 html.escape，调用点实际是 html.escape
            'from html import escape\nconsole.print(f"{escape(name)}")',
            # 函数内重绑定只污染该函数
            'def f():\n    from html import escape\n    console.print(f"{escape(name)}")',
            # 非 import 重绑定
            'escape = str\nconsole.print(f"{escape(name)}")',
            'def f(escape):\n    console.print(f"{escape(name)}")',
            # Lambda 形参是独立作用域，体内调用必须按形参判定（#322 复审 🟡3）
            'g = lambda escape: console.print(f"{escape(name)}")',
            # 类体是独立作用域：类体内 unsafe import 不得被模块级 safe import 掩护（#322 复审 🟡3）
            'class C:\n    from html import escape\n    console.print(f"{escape(name)}")',
            # 推导式目标在 Python 3 是独立作用域（#322 复审 🟡3）
            '[console.print(f"{escape(name)}") for escape in [html_escape]]',
        ],
    )
    def test_unsafe_rebinding_is_flagged(self, tmp_path: Path, snippet: str) -> None:
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet + "\n", encoding="utf-8")
        violations = find_violations(tmp_path)
        assert violations, f"守卫漏报重绑定：{snippet}"
        assert any("escape(name)" in v.expr for v in violations), [v.expr for v in violations]

    @pytest.mark.parametrize(
        "snippet",
        [
            # 别名导入
            'from rich.markup import escape as esc\nconsole.print(f"{esc(name)}")',
            # 先 unsafe 后 safe：最后一次绑定安全
            'from html import escape\nfrom rich.markup import escape\nconsole.print(f"{escape(name)}")',
            # 不同名别名不污染
            'from html import escape as html_escape\nconsole.print(f"{escape(name)}")',
            # 函数内 lazy safe import；用**模块头里不存在的别名**，夹具自身才具备区分力
            # （若作用域收集忽略函数体，local_escape 无绑定 ⇒ 本用例转红，#322 复审 🟡5）
            'def f():\n    from rich.markup import escape as local_escape\n    console.print(f"{local_escape(name)}")',
            # Lambda 形参不得泄进外层（#322 复审 🟡3 假阳）
            'g = lambda escape: 1\nconsole.print(f"{escape(name)}")',
            # 仅注解不创建绑定（#322 复审 🟡3 假阳）
            'escape: str\nconsole.print(f"{escape(name)}")',
            # 无关函数里的 unsafe import 不得污染模块级调用
            'def f():\n    from html import escape\n    return escape("x")\nconsole.print(f"{escape(name)}")',
            # display_repr 是安全出口
            'console.print(f"{display_repr(name)}")',
        ],
    )
    def test_safe_scoped_imports_are_not_flagged(self, tmp_path: Path, snippet: str) -> None:
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet + "\n", encoding="utf-8")
        violations = find_violations(tmp_path)
        assert not violations, f"守卫误报：{[str(v) for v in violations]}"


class TestGuardClassScope:
    """类体作用域对方法 / 嵌套作用域不可见（Python 语义；#322 终审 🟡4）。"""

    def test_method_does_not_see_class_body_binding(self, tmp_path: Path) -> None:
        """模块 unsafe ``html.escape`` + 类体 safe import：方法实际用模块绑定 ⇒ 必须报违规。"""
        snippet = (
            "from html import escape\n"
            "class C:\n"
            "    from rich.markup import escape\n"
            "    def m(self):\n"
            '        console.print(f"{escape(name)}")\n'
        )
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet, encoding="utf-8")
        violations = find_violations(tmp_path)
        assert violations, "类体 safe import 掩护了方法里的模块级 html.escape（假阴）"

    def test_method_uses_module_binding_despite_class_body_shadow(self, tmp_path: Path) -> None:
        """类体 ``escape = str`` 不得污染方法：方法实际用模块级 rich.escape ⇒ 必须放行。"""
        snippet = (
            "class C:\n"
            "    escape = str\n"
            "    def m(self):\n"
            '        console.print(f"{escape(name)}")\n'
        )
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet, encoding="utf-8")
        violations = find_violations(tmp_path)
        assert not violations, f"类体绑定误伤了方法（假阳）：{[str(v) for v in violations]}"

    def test_nested_class_body_does_not_see_outer_class(self, tmp_path: Path) -> None:
        """``class A: x=1; class B: y=x`` 是 NameError：外层类体名对嵌套类体不可见。"""
        snippet = (
            "class A:\n"
            "    escape = str\n"
            "    class B:\n"
            '        console.print(f"{escape(name)}")\n'
        )
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet, encoding="utf-8")
        violations = find_violations(tmp_path)
        assert not violations, f"嵌套类体误伤了模块级 rich.escape（假阳）：{[str(v) for v in violations]}"

    def test_nested_class_body_does_not_see_outer_class_binding(self, tmp_path: Path) -> None:
        """外层类体 safe import 掩护嵌套类体里的模块 unsafe escape（假阴）。"""
        snippet = (
            "from html import escape\n"
            "class A:\n"
            "    from rich.markup import escape\n"
            "    class B:\n"
            '        console.print(f"{escape(name)}")\n'
        )
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet, encoding="utf-8")
        violations = find_violations(tmp_path)
        assert violations, "外层类体 safe import 掩护了嵌套类体的 html.escape（假阴）"

    def test_nested_class_body_keeps_module_binding_despite_outer_shadow(self, tmp_path: Path) -> None:
        """外层类体 ``escape = str`` 不得污染嵌套类体（模块级 rich.escape，假阳）。"""
        snippet = (
            "class A:\n"
            "    escape = str\n"
            "    class B:\n"
            '        console.print(f"{escape(name)}")\n'
        )
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet, encoding="utf-8")
        violations = find_violations(tmp_path)
        assert not violations, f"外层类体绑定误伤了嵌套类体（假阳）：{[str(v) for v in violations]}"

    def test_comprehension_in_class_body_does_not_see_class_binding(self, tmp_path: Path) -> None:
        """类体 safe import 掩护推导式里的模块 unsafe escape（Python 推导式看不到类体名，假阴）。"""
        snippet = (
            "from html import escape\n"
            "class A:\n"
            "    from rich.markup import escape\n"
            '    [console.print(f"{escape(name)}") for _ in range(1)]\n'
        )
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet, encoding="utf-8")
        violations = find_violations(tmp_path)
        assert violations, "类体 safe import 掩护了推导式里的 html.escape（假阴）"

    def test_comprehension_in_class_body_keeps_module_binding_despite_shadow(self, tmp_path: Path) -> None:
        """类体 ``escape = str`` 不得污染推导式（模块级 rich.escape，假阳）。"""
        snippet = (
            "class A:\n"
            "    escape = str\n"
            '    [console.print(f"{escape(name)}") for _ in range(1)]\n'
        )
        (tmp_path / "sample.py").write_text(_SYNTHETIC_IMPORTS + snippet, encoding="utf-8")
        violations = find_violations(tmp_path)
        assert not violations, f"类体绑定误伤了推导式（假阳）：{[str(v) for v in violations]}"


class TestNoHandWrittenEscapeRepr:
    """迁移锁：CLI 展示面不得再手写 ``escape(repr(...))``，一律走 ``display_repr``（#322 C）。"""

    def test_cli_has_no_escape_repr_sites(self) -> None:
        leftovers: list[str] = []
        for root in SCAN_ROOTS:
            paths = sorted(root.rglob("*.py")) if root.is_dir() else [root]
            for path in paths:
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call) or _call_name(node) != "escape" or not node.args:
                        continue
                    argument = node.args[0]
                    if isinstance(argument, ast.Call) and _call_name(argument) == "repr":
                        leftovers.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")
        assert not leftovers, "以下展示点仍手写 escape(repr(...))，应改 display_repr(...)：\n" + "\n".join(leftovers)
