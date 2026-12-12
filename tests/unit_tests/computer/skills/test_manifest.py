# -*- coding: utf-8 -*-
# filename: test_manifest.py
# @Time    : 2026/05/26
# @Author  : JQQ
# @Email   : jqq1716@gmail.com
# @Software: PyCharm
"""
Plugin manifest 解析单元测试（v0.2.1 #63）—— marketplace.json / plugin.json / mcp-servers/<n>.json
Plugin manifest parsing unit tests: marketplace.json / plugin.json / mcp-servers/<n>.json.

SDK 设计 / Design: python-sdk docs/design-0.2.1-cli-marketplace-ux.md §3.2–3.5 / §3.3。

测试意图 / Test intentions（纯解析，无 git / manager）:
- marketplace.json：present/缺失抛/非对象抛；iter/find entry；pluginRoot 默认。
- plugin.json：present/缺失→{}/损坏→{}（best-effort）。
- version 优先级 entry > plugin.json > commitSha。
- mcp-servers：枚举一级、排除 inputs.json、sorted、缺目录→[]；stdio/sse/streamable round-trip；
  文件名≠name 抛；畸形 JSON 抛；非法 config 抛；load 任一失败即抛、空→[]。
"""

import json
from pathlib import Path

import pytest

from a2c_smcp.computer.mcp_clients.model import SseServerConfig, StdioServerConfig, StreamableHttpServerConfig
from a2c_smcp.computer.skills.manifest import (
    COMPONENT_FIELDS,
    PluginManifestError,
    check_strict_conflict,
    entry_declares_component,
    entry_is_strict,
    enumerate_bundled_server_files,
    find_plugin_entry,
    iter_plugin_entries,
    load_bundled_servers,
    manifest_declared_components,
    parse_bundled_server,
    plugin_root_base,
    plugin_skill_container_dirs,
    read_marketplace_manifest,
    read_plugin_metadata,
    resolve_plugin_version,
    resolve_skill_override_dirs,
)


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _stdio(name: str, command: str = "node") -> dict:
    return {"name": name, "type": "stdio", "server_parameters": {"command": command}}


# ── marketplace.json ─────────────────────────────────────────────────────────
def test_read_marketplace_manifest_ok(tmp_path: Path) -> None:
    manifest = {
        "name": "acme",
        "owner": {"name": "X"},
        "metadata": {"pluginRoot": "./plugins"},
        "plugins": [{"name": "audit", "source": "audit", "version": "1.2.0"}],
    }
    _write_json(tmp_path / ".tfrobot-plugin" / "marketplace.json", manifest)

    out = read_marketplace_manifest(tmp_path)
    assert out["name"] == "acme"
    assert plugin_root_base(out) == "./plugins"
    assert [e["name"] for e in iter_plugin_entries(out)] == ["audit"]
    entry = find_plugin_entry(out, "audit")
    assert entry is not None and entry["source"] == "audit"
    assert find_plugin_entry(out, "missing") is None


@pytest.mark.parametrize("dirty_name", ["alice%3Apw%40host", "x:pw%40host"])
def test_marketplace_manifest_error_redacts_encoded_credential_path(tmp_path: Path, dirty_name: str) -> None:
    """#329 A1 真实 sink：manifest 错误消息里的路径经共享原语，编码/单字母用户名凭据不随异常上屏。"""
    from a2c_smcp.computer.skills.manifest import PluginManifestError, read_marketplace_manifest

    dirty = tmp_path / dirty_name
    with pytest.raises(PluginManifestError) as excinfo:
        read_marketplace_manifest(dirty)

    message = str(excinfo.value)
    assert "alice%3A" not in message and "pw%40" not in message and "x:pw" not in message
    assert "<redacted-git-source>" in message


def test_read_marketplace_manifest_absent_raises(tmp_path: Path) -> None:
    with pytest.raises(PluginManifestError):
        read_marketplace_manifest(tmp_path)


def test_read_marketplace_manifest_non_object_raises(tmp_path: Path) -> None:
    _write_json(tmp_path / ".tfrobot-plugin" / "marketplace.json", ["not", "an", "object"])
    with pytest.raises(PluginManifestError):
        read_marketplace_manifest(tmp_path)


def test_plugin_root_base_defaults() -> None:
    assert plugin_root_base({}) == "./plugins"
    assert plugin_root_base({"metadata": {"pluginRoot": "  "}}) == "./plugins"  # 空白回退默认


def test_iter_plugin_entries_non_array_or_missing() -> None:
    assert iter_plugin_entries({"plugins": "oops"}) == []
    assert iter_plugin_entries({}) == []
    # 非对象条目被跳过
    assert iter_plugin_entries({"plugins": [{"name": "a"}, "junk", 42]}) == [{"name": "a"}]


# ── plugin.json ──────────────────────────────────────────────────────────────
def test_read_plugin_metadata_ok(tmp_path: Path) -> None:
    _write_json(tmp_path / ".tfrobot-plugin" / "plugin.json", {"name": "audit", "version": "1.2.0"})
    assert read_plugin_metadata(tmp_path)["version"] == "1.2.0"


def test_read_plugin_metadata_absent(tmp_path: Path) -> None:
    assert read_plugin_metadata(tmp_path) == {}


def test_read_plugin_metadata_corrupt_degrades(tmp_path: Path) -> None:
    p = tmp_path / ".tfrobot-plugin" / "plugin.json"
    p.parent.mkdir(parents=True)
    p.write_text("{not json", encoding="utf-8")
    assert read_plugin_metadata(tmp_path) == {}  # best-effort → {}


# ── version 优先级 ───────────────────────────────────────────────────────────
def test_resolve_plugin_version_priority() -> None:
    assert resolve_plugin_version({"version": "9.9"}, {"version": "1.0"}, "sha") == "9.9"  # entry 胜
    assert resolve_plugin_version({}, {"version": "1.0"}, "sha") == "1.0"  # plugin.json 次之
    assert resolve_plugin_version({}, {}, "sha") == "sha"  # commitSha 兜底
    assert resolve_plugin_version({}, {}, None) is None


# ── mcp-servers/ ─────────────────────────────────────────────────────────────
def test_enumerate_excludes_inputs_and_non_json_and_sorts(tmp_path: Path) -> None:
    d = tmp_path / "mcp-servers"
    d.mkdir()
    for n in ("b", "a"):
        _write_json(d / f"{n}.json", _stdio(n))
    _write_json(d / "inputs.json", {"inputs": []})  # 排除（入池归 #65）
    (d / "notes.txt").write_text("x", encoding="utf-8")  # 非 .json 排除

    files = enumerate_bundled_server_files(tmp_path)
    assert [f.name for f in files] == ["a.json", "b.json"]  # sorted、排除 inputs.json + 非 json


def test_enumerate_missing_dir(tmp_path: Path) -> None:
    assert enumerate_bundled_server_files(tmp_path) == []


def test_parse_bundled_server_stdio(tmp_path: Path) -> None:
    p = tmp_path / "mcp-servers" / "figma.json"
    _write_json(p, _stdio("figma"))
    cfg = parse_bundled_server(p)
    assert isinstance(cfg, StdioServerConfig) and cfg.name == "figma"


def test_parse_bundled_server_sse(tmp_path: Path) -> None:
    p = tmp_path / "mcp-servers" / "remote.json"
    _write_json(p, {"name": "remote", "type": "sse", "server_parameters": {"url": "https://x/sse"}})
    cfg = parse_bundled_server(p)
    assert isinstance(cfg, SseServerConfig) and cfg.name == "remote"


def test_parse_bundled_server_streamable(tmp_path: Path) -> None:
    p = tmp_path / "mcp-servers" / "http.json"
    _write_json(p, {"name": "http", "type": "streamable", "server_parameters": {"url": "https://x/mcp"}})
    cfg = parse_bundled_server(p)
    assert isinstance(cfg, StreamableHttpServerConfig) and cfg.name == "http"


def test_parse_bundled_server_stem_mismatch_raises(tmp_path: Path) -> None:
    p = tmp_path / "mcp-servers" / "wrongname.json"
    _write_json(p, _stdio("figma"))  # stem 'wrongname' != name 'figma'
    with pytest.raises(PluginManifestError, match="filename stem"):
        parse_bundled_server(p)


def test_parse_bundled_server_malformed_json_raises(tmp_path: Path) -> None:
    p = tmp_path / "mcp-servers" / "x.json"
    p.parent.mkdir(parents=True)
    p.write_text("{bad", encoding="utf-8")
    with pytest.raises(PluginManifestError):
        parse_bundled_server(p)


def test_parse_bundled_server_invalid_config_raises(tmp_path: Path) -> None:
    p = tmp_path / "mcp-servers" / "bad.json"
    _write_json(p, {"name": "bad", "type": "stdio"})  # stdio 缺 server_parameters → ValidationError → 抛
    with pytest.raises(PluginManifestError):
        parse_bundled_server(p)


def test_load_bundled_servers_all(tmp_path: Path) -> None:
    d = tmp_path / "mcp-servers"
    d.mkdir()
    _write_json(d / "figma.json", _stdio("figma"))
    _write_json(d / "blender.json", _stdio("blender"))
    servers = load_bundled_servers(tmp_path)
    assert sorted(s.name for s in servers) == ["blender", "figma"]


def test_load_bundled_servers_any_malformed_raises(tmp_path: Path) -> None:
    d = tmp_path / "mcp-servers"
    d.mkdir()
    _write_json(d / "ok.json", _stdio("ok"))
    (d / "broken.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(PluginManifestError):
        load_bundled_servers(tmp_path)


def test_load_bundled_servers_empty(tmp_path: Path) -> None:
    assert load_bundled_servers(tmp_path) == []


# ── strict mode + entry.skills override（§4.3/§4.4，loading-behavior §1/§4/§6；#80）─────────────
def test_entry_is_strict_default_and_explicit() -> None:
    assert entry_is_strict({}) is True  # 缺省 → True（默认更宽松、容错）
    assert entry_is_strict({"strict": False}) is False
    assert entry_is_strict({"strict": True}) is True
    assert entry_is_strict({"strict": "false"}) is True  # 非 bool → 容错 True


def test_manifest_declared_components() -> None:
    # 六字段任一真值即声明；falsy（空 dict/list/None/缺）不算
    assert manifest_declared_components({}) == []
    assert manifest_declared_components({"skills": [], "commands": None, "version": "1.0"}) == []
    assert manifest_declared_components({"skills": ["x"], "mcpServers": {"s": {}}, "version": "1.0"}) == ["skills", "mcpServers"]
    assert manifest_declared_components({"hooks": "h", "agents": "a", "lspServers": {"l": {}}}) == ["agents", "hooks", "lspServers"]


def test_entry_declares_component_json_truth_table() -> None:
    """#271：声明态判据的真值表（镜像 rust ``entry_declares_component``）。

    **本用例钉的是文档化真值表，不宣称变异可杀**（Issue #271 裁决）：JSON 解码值域上 ``bool(value)`` 与本
    判据同表，把实现换成 ``bool`` 仍会全绿——这是刻意接受的口径，因为两条路径在真实输入上等价。真正与
    ``bool`` 分叉的只有**非 JSON 类型**（见下一条用例），而它在本仓不可达（调用方一律传 ``json.loads`` 结果）。
    """
    falsy = [None, False, 0, 0.0, "", [], {}]
    for value in falsy:
        assert entry_declares_component({"k": value}, "k") is False, value
    truthy = [True, 1, -1, 0.5, "x", [123], [0], {"x": 1}, {"x": 0}]
    for value in truthy:
        assert entry_declares_component({"k": value}, "k") is True, value
    assert entry_declares_component({}, "k") is False  # 缺键 = 未声明
    assert entry_declares_component({"other": "v"}, "k") is False  # 只看指定键


def test_entry_declares_component_non_json_fallback_is_fail_closed() -> None:
    """#271 已知边界：非 JSON 类型一律算「已声明」（fail-closed 取真）。

    ``bool()`` 对这些值可能为假（``set()`` / 自定义对象），本判据落到末尾 ``return True``——这是刻意的：
    「判不准就当作已声明」让调用方走失败/诊断路径（strict 冲突报错、零投影失败），而不是静默放行。
    **本仓不可达**（``read_plugin_metadata`` / ``read_marketplace_manifest`` 都返回 ``json.loads`` 结果），
    但嵌入宿主可能自行构造，故把语义钉死，避免将来被当作 bug「修」成 fail-open。
    """
    for value in (set(), frozenset(), b"", object(), (), (1,), ("a",)):
        assert entry_declares_component({"k": value}, "k") is True, value
    # 空 tuple 是这条边界的**承重点**：``tuple`` 曾与 ``(str, list, dict)`` 同列走 ``len`` 分支 → ``()`` 判假，
    # 与「非 JSON 取真」的承诺自相矛盾（审查 🟡1）。JSON 无 tuple，故它必须落到末尾 fallback。
    assert entry_declares_component({"skills": ()}, "skills") is True


def test_manifest_declared_components_shares_entry_declares_component(monkeypatch: pytest.MonkeyPatch) -> None:
    """#271：``manifest_declared_components`` 与 ``entry_declares_component`` **结构共用**（口径不漂移）。

    只比输出不足以发现漂移——JSON 值上 Python 真值与 JSON 真值同表，退回旧写法
    ``[f for f in COMPONENT_FIELDS if plugin_manifest.get(f)]`` 照样全绿（审查 🟡2）。故用 spy 断言
    「每个字段各经一次单一权威判定」。
    """
    from a2c_smcp.computer.skills import manifest as manifest_mod

    seen: list[str] = []
    original = manifest_mod.entry_declares_component

    def _spy(entry: dict, key: str) -> bool:
        seen.append(key)
        return original(entry, key)

    monkeypatch.setattr(manifest_mod, "entry_declares_component", _spy)

    assert manifest_declared_components({"skills": ["x"], "hooks": 0}) == ["skills"]
    assert seen == list(COMPONENT_FIELDS)  # 六字段逐一委托，不是另写一套真值


def test_check_strict_conflict_false_with_components_raises() -> None:
    # strict=false + plugin.json 声明组件 → 拒绝加载（红→绿核心）
    with pytest.raises(PluginManifestError, match="conflicting manifests"):
        check_strict_conflict({"strict": False}, {"skills": ["mine"]})
    with pytest.raises(PluginManifestError, match="conflicting manifests"):
        check_strict_conflict({"strict": False}, {"commands": "cmds"})  # 即便本 SDK 不消费 commands 仍判冲突


def test_check_strict_conflict_false_metadata_only_ok() -> None:
    # strict=false + plugin.json 仅元数据（无组件）→ 不冲突
    check_strict_conflict({"strict": False}, {"version": "1.0", "description": "d", "author": {"name": "x"}})
    check_strict_conflict({"strict": False}, {})  # 缺 plugin.json → {} → 不冲突


def test_check_strict_conflict_true_never_conflicts() -> None:
    # strict=true（默认）恒不冲突：plugin.json 权威 + 条目追加合并
    check_strict_conflict({}, {"skills": ["mine"], "commands": "c"})
    check_strict_conflict({"strict": True}, {"mcpServers": {"s": {}}})


def test_resolve_skill_override_dirs_entry_string_and_array(tmp_path: Path) -> None:
    (tmp_path / "extra-skills").mkdir()
    (tmp_path / "more").mkdir()
    # entry.skills string
    assert resolve_skill_override_dirs({"skills": "extra-skills"}, {}, tmp_path, strict=True) == [(tmp_path / "extra-skills").resolve()]
    # entry.skills array（去重保序）
    out = resolve_skill_override_dirs({"skills": ["extra-skills", "more", "extra-skills"]}, {}, tmp_path, strict=True)
    assert out == [(tmp_path / "extra-skills").resolve(), (tmp_path / "more").resolve()]


def test_resolve_skill_override_dirs_plugin_json_only_when_strict(tmp_path: Path) -> None:
    (tmp_path / "pj-skills").mkdir()
    # strict=true → 取 plugin.json.skills
    assert resolve_skill_override_dirs({}, {"skills": "pj-skills"}, tmp_path, strict=True) == [(tmp_path / "pj-skills").resolve()]
    # strict=false → 不取 plugin.json.skills（plugin 组件权威已交 entry；冲突另由 check_strict_conflict 拦）
    assert resolve_skill_override_dirs({}, {"skills": "pj-skills"}, tmp_path, strict=False) == []


def test_resolve_skill_override_dirs_entry_always_taken_regardless_of_strict(tmp_path: Path) -> None:
    # 契约锁定：entry.skills「恒取」（strict 无关）——strict=false 下 entry.skills 仍解析，仅 plugin.json.skills 被忽略
    (tmp_path / "entry-skills").mkdir()
    (tmp_path / "pj-skills").mkdir()
    out = resolve_skill_override_dirs(
        {"skills": "entry-skills"},
        {"skills": "pj-skills"},
        tmp_path,
        strict=False,
    )
    assert out == [(tmp_path / "entry-skills").resolve()]  # entry 恒取；plugin.json 在 strict=false 下忽略


def test_resolve_skill_override_dirs_traversal_and_non_dir_skipped(tmp_path: Path) -> None:
    (tmp_path / "ok").mkdir()
    (tmp_path / "afile").write_text("x", encoding="utf-8")
    out = resolve_skill_override_dirs(
        {"skills": ["../escape", "ok", "afile", "nonexistent"]},
        {},
        tmp_path,
        strict=True,
    )
    assert out == [(tmp_path / "ok").resolve()]  # 越界 ../escape 跳过、非目录 afile 跳过、不存在跳过


# ── SKILL 发现容器集单点（#271）/ single-point container set ─────────────────────
def test_plugin_skill_container_dirs_convention_first_then_overrides(tmp_path: Path) -> None:
    """约定 ``skills/`` 恒在首位，其后按序追加声明覆写容器（覆写为 resolve 后路径）。"""
    (tmp_path / "extra").mkdir()
    out = plugin_skill_container_dirs({"skills": ["extra"]}, {}, tmp_path, strict=True)
    assert out == [tmp_path / "skills", (tmp_path / "extra").resolve()]


def test_plugin_skill_container_dirs_convention_not_validated(tmp_path: Path) -> None:
    """约定容器不存在也照列——单点只做集合成，存在性归消费方（staging WARNING / enable 预检计数）。"""
    assert plugin_skill_container_dirs({}, {}, tmp_path, strict=True) == [tmp_path / "skills"]


def test_plugin_skill_container_dirs_entry_always_plugin_json_only_when_strict(tmp_path: Path) -> None:
    """entry.skills 恒取；plugin.json.skills 仅 strict=true 追加（与 resolve_skill_override_dirs 同口径）。"""
    (tmp_path / "entry-skills").mkdir()
    (tmp_path / "pj-skills").mkdir()
    args = ({"skills": "entry-skills"}, {"skills": "pj-skills"}, tmp_path)
    assert plugin_skill_container_dirs(*args, strict=True) == [
        tmp_path / "skills",
        (tmp_path / "entry-skills").resolve(),
        (tmp_path / "pj-skills").resolve(),
    ]
    assert plugin_skill_container_dirs(*args, strict=False) == [
        tmp_path / "skills",
        (tmp_path / "entry-skills").resolve(),
    ]


def test_plugin_skill_container_dirs_override_escape_excluded(tmp_path: Path) -> None:
    """覆写越界（目标真实存在）被过滤——escape 防线在单点内（消费方不再复查）。"""
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (tmp_path / "outside").mkdir()  # 越界目标真实存在：排除只能来自 is_within，而非「目录不存在」
    out = plugin_skill_container_dirs({"skills": "../outside"}, {}, plugin_root, strict=True)
    assert out == [plugin_root / "skills"]


def test_plugin_skill_container_dirs_override_missing_dir_excluded(tmp_path: Path) -> None:
    """声明但不存在的覆写目录被过滤（装载侧只记 WARNING 跳过，不进入容器集）。"""
    out = plugin_skill_container_dirs({"skills": "no-such-dir"}, {}, tmp_path, strict=True)
    assert out == [tmp_path / "skills"]


def test_plugin_skill_container_dirs_override_path_resolved(tmp_path: Path) -> None:
    """覆写按 resolve 后路径返回：``sub/../extra`` 归一为 ``extra``（未 resolve 的直连实现会转红）。"""
    (tmp_path / "sub").mkdir()
    (tmp_path / "extra").mkdir()
    out = plugin_skill_container_dirs({"skills": "sub/../extra"}, {}, tmp_path, strict=True)
    assert out[1] == (tmp_path / "extra").resolve()
    assert out[1] != tmp_path / "sub" / ".." / "extra"  # 字面 join 与归一后路径不相等（防同值致盲）
