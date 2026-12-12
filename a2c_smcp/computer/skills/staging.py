# -*- coding: utf-8 -*-
# filename: staging.py
# @Time    : 2026/05/24
# @Author  : JQQ
# @Email   : jqq1716@gmail.com
# @Software: PyCharm
"""
SKILL staging：mcp 源物化 + user 源 DropIn 就地发现（v0.2.1）
SKILL staging: mcp-source materialization + user-source in-place DropIn discovery (v0.2.1)

协议依据 / Protocol: a2c-smcp-protocol docs/specification/skill.md §3（MCP source 模式 mounted/archive/
                      resources）、§4（包根目录名 = frontmatter.name）、§12（Computer 完整消费 cursor）。
SDK 设计 / Design: python-sdk docs/design-0.2.1-skill-computer-management.md §5.2；
                   docs/design-0.2.1-cli-marketplace-ux.md §2.3 / §5.0（user 源 DropIn）。

本模块实现三源 staging：**mcp 源** 物化（#59）、**user 源** DropIn 发现（#60）、**marketplace git 源**
clone/refresh + plugin 扫描（#61，依 plugin source 5 类，见 :mod:`~a2c_smcp.computer.skills.sources`）。
This module implements three-source staging: **mcp-source** materialization (#59), **user-source**
DropIn discovery (#60), and **marketplace git-source** clone/refresh + plugin scan (#61).

marketplace 流程 / marketplace flow（对账编排 / additive-only diff 归 reconciler #62，本模块只提供「clone 单个
marketplace + 解析 plugin source + 扫描 skills + 注册」原语）：
1. 按 ``{type:"git", url}`` ``git clone --depth 1``（SSH→HTTPS 回退、``GIT_TERMINAL_PROMPT=0``、超时默认
   120s）到 ``<home>/marketplace/.staging-*/``，读清单名并过身份判定后**原子换入** ``<home>/marketplace/<mp>/``
   （#260：换入前拒绝则旧 clone 零损伤；已存在且 ``refresh`` 同样重 clone + 换入，不再原地 ``git pull``）；
2. 读 ``.tfrobot-plugin/marketplace.json`` 枚举 ``plugins[]``（``metadata.pluginRoot`` 默认 ``./plugins``）；
3. 每个 plugin：``resolve_plugin_source`` 定位 plugin 根（相对路径在 clone 内 / ``git-subdir`` sparse clone /
   ``url``·``github``·``cnb`` 独立 clone 到 ``<home>/marketplace/.plugins/<mp>/<plugin>/``）；
4. 扫 ``<plugin 根>/skills/<skill>/SKILL.md``，``name = <plugin>:<skill>``（``<plugin>`` = entry.name、
   ``<skill>`` = skill 目录 basename，frontmatter 仅作显示名、不改 ID）→ 注册进 :class:`SkillRegistry`；
5. 写 ``known_marketplaces.json`` 物化记录（installLocation / commitSha / lastUpdated / autoUpdate）。
``installed_plugins.json`` 写入、``enabledPlugins`` 过滤、bundled MCP server 注册**不在本模块**（归 #62 /
plugin install / #53）；``plugin_filter`` 形参供 #62 注入 ``enabledPlugins ∩ installed``。

**覆写 / strict（已落地，#80）**：marketplace 条目 / plugin.json 的 ``skills`` 组件路径**覆写**（protocol-v1 §4.3）
与约定 ``skills/`` 的容器集合成由
:func:`~a2c_smcp.computer.skills.manifest.plugin_skill_container_dirs` 单点承载（#271，装载扫描与 enable 预检共用）；
**strict mode 冲突检测**（§4.4：``strict=false`` + plugin.json 声明组件 → 硬错误）由
:func:`~a2c_smcp.computer.skills.manifest.check_strict_conflict` 在 :func:`_stage_one_plugin` 内执行。

mcp 流程 / mcp flow：
1. 经 ``manager.list_skill_resources`` 完整消费 cursor 拿到 server 全量 ``skill://`` 资源；
2. 其中带 ``_meta.source∈{mounted,archive,resources}`` 者为 **SKILL 根**，按模式物化到
   ``<home>/mcp/<bundle_id>/<skill>/``（marketplace SKILL v1 §2 包结构）：
   - **mounted**：``_meta.mount_dir`` 本地目录 → 复制进 staging（自包含，避免符号链接绕过沙箱）；
   - **archive**：HTTP 拉 ``_meta.archive_uri`` → 校验 ``archive_sha256``（若有）+ 大小/解压/成员数上限（防 tar·zip bomb）
     → 安全解包（防穿越/拒符号链接）；
   - **resources**：枚举 ``skill://<root>/**`` 子资源，逐个 ``resources/read``，按相对路径安全写入 staging。
3. 读 staged ``SKILL.md`` 的 YAML frontmatter 作为元数据权威源（§3：不镜像进 ``_meta``）；
   包根目录名校正为 ``frontmatter.name``（§4）；
4. 合成 ``A2CSkillRef``（name = ``mcp:<bundle_id>:<frontmatter.name>``，``<server>`` 段 = server 的
   **bundle_id 原样**——skill.md §1.3；display ``name`` 允许碰撞、永不做键）→ 注册进 :class:`SkillRegistry`。

user 流程 / user flow（与 mcp 的关键差异）：**就地发现、不复制进 SKILL Home**。扫描发现根
``$A2C_SKILL_HOME/user/``（全局个人；#116 起仅 home 单根，workdir 维度 SKILL 已下沉 MCP 服务经
``skill://`` 承载）；发现单元 ``<root>/<skill>/SKILL.md``（根下**一级**）。
- **name = 目录 basename**（单段裸名，§5.0）——就地目录不可改名，与 sandbox 的 name 寻址（S2）一致；
  ``frontmatter.name`` 仅参考（不一致记 DEBUG）；basename 非严格 kebab → 跳过。
- 深于一级的 ``SKILL.md``（``<root>/a/b/SKILL.md``）→ 忽略 + DEBUG（user 源单段命名，不嵌套）。
- 重扫幂等：已注册 → ``update``（含孤儿恢复），否则 ``register``；磁盘删除项的孤儿标记交 reconciler（#62）/
  watcher（#67）按返回的发现 name 列表 diff，本函数不负责。

失败降级 / Failure isolation：任一 SKILL 物化/解析失败 → 记 ERROR、清理半成品、跳过该 SKILL，
**不**阻断其余、**不**抛给上层（skill.md §1.5：batch 接口对部分失败健壮）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import os
import re
import shutil
import tarfile
import time
import traceback
import uuid
import zipfile
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from mcp.types import BlobResourceContents, ReadResourceResult, Resource, TextResourceContents

from a2c_smcp.computer.mcp_clients.skill_enumeration import SkillResourceEnumeration
from a2c_smcp.computer.settings.schema import is_valid_marketplace_name
from a2c_smcp.computer.skills.home import (
    SOURCE_MARKETPLACE,
    SOURCE_MCP,
    SOURCE_USER,
    marketplace_skill_dir,
    mcp_skill_dir,
    user_dropin_root,
)
from a2c_smcp.computer.skills.manifest import (
    SKILLS_SUBDIR,
    PluginManifestError,
    check_strict_conflict,
    entry_is_strict,
    plugin_skill_container_dirs,
    read_marketplace_manifest,
    read_plugin_metadata,
    resolve_plugin_version,
)
from a2c_smcp.computer.skills.manifest import (
    plugin_root_base as resolve_plugin_root_base,
)
from a2c_smcp.computer.skills.marketplace_identity import (
    MANIFEST_NAME_BASELINE_FIELD,
    REASON_DANGLING_REFERENCES,
    REASON_EXPECTED_NAME_MISMATCH,
    REASON_INVALID_NAME,
    REASON_NAME_CONFLICT,
    REASON_SOURCE_CONFLICT,
    MarketplaceIdentityError,
    MarketplaceNameChangeError,
    display_source,
    intent_reference_pids,
    read_manifest_marketplace_name,
    redact_ledger_key,
    registered_name_for_source,
    same_source,
)
from a2c_smcp.computer.skills.naming import (
    SkillNameError,
    synthesize_marketplace_name,
    synthesize_mcp_name,
    synthesize_user_name,
)
from a2c_smcp.computer.skills.registry import SkillRegistry
from a2c_smcp.computer.skills.sources import (
    GitCloneSpec,
    LocalPluginSource,
    SkillSourceError,
    marketplace_clone_url,
    redact_source_display,
    resolve_plugin_source,
    safe_exception_text,
)
from a2c_smcp.smcp import A2CSkillRef
from a2c_smcp.utils.git_url import (
    git_url_for_display,
    redact_git_urls_in_text,
    sanitize_git_text,
    sanitize_path_for_diagnostics,
    sanitize_segment_for_diagnostics,
    sanitize_text_for_diagnostics,
    sanitize_value_for_diagnostics,
)
from a2c_smcp.utils.logger import get_logger
from a2c_smcp.utils.path import is_within

if TYPE_CHECKING:
    # settings.store 经 skills.home 反向依赖本包，运行时改用 _record_known_marketplace 内的惰性 import 破环；
    # 此处仅供类型标注（本模块 from __future__ import annotations，注解全惰性求值，不在运行时触发导入）。
    from a2c_smcp.computer.settings.store import KnownMarketplacesFile, MarketplaceRecord

logger = get_logger(__name__)

SKILL_MD = "SKILL.md"
SKILL_URI_PREFIX = "skill://"
_MCP_SOURCE_MODES = frozenset({"mounted", "archive", "resources"})

# 独立 clone 的 plugin（url/github/cnb/git-subdir）落点命名空间——置于 marketplace/ 下以 "." 起首的目录，
# 与 catalog clone（<home>/marketplace/<mp>/）物理隔离、且不与 kebab marketplace 名冲突。
_EXTERNAL_PLUGINS_NS = ".plugins"

# git clone/pull 默认超时（秒）/ Default git clone/pull timeout (design §2.2: 默认 120s)。
DEFAULT_GIT_TIMEOUT = 120.0

# scp-like / ssh:// → https 回退的解析（SSH→HTTPS fallback，design §2.2）/ ssh→https rewrite patterns。
_SSH_SCHEME_RE = re.compile(r"^ssh://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+)$")
_SSH_SCP_LIKE_RE = re.compile(r"^[\w.+-]+@([\w.-]+):(.+)$")

# 归档安全上界（防 tar/zip bomb OOM；可信源模型下为安全网，默认宽松，后续可配置化）。
# Archive safety bounds (bomb guard): generous defaults under the trusted-source model.
MAX_ARCHIVE_DOWNLOAD_BYTES = 64 * 1024 * 1024  # 压缩态下载上限 / compressed download cap (64 MiB)
MAX_EXTRACTED_BYTES = 256 * 1024 * 1024  # 解压累计字节上限 / cumulative uncompressed cap (256 MiB)
MAX_ARCHIVE_MEMBERS = 10_000  # 成员数上限（防海量小文件 bomb）/ member-count cap

# 物化所需的最小 manager 协议（便于测试注入 fake）/ Minimal manager protocol for materialization (mockable).
ArchiveFetcher = Callable[[str], Awaitable[bytes]]


class SkillStagingError(Exception):
    """staging 物化失败（穿越/校验/格式等）/ Materialization failure (traversal / checksum / format)。"""


# ── frontmatter ───────────────────────────────────────────────────────────
def parse_skill_frontmatter(skill_md_text: str) -> dict[str, Any]:
    """
    解析 SKILL.md 头部 YAML frontmatter（``---`` 包裹）/ Parse the leading YAML frontmatter of SKILL.md。

    无 frontmatter 或解析失败 → 返回 ``{}``（调用方据缺字段判废）。
    """
    if not skill_md_text.startswith("---"):
        return {}
    # 以行级定位首尾 --- 之间的 YAML 块
    lines = skill_md_text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            block = "\n".join(lines[1:i])
            try:
                data = yaml.safe_load(block)
            except yaml.YAMLError as e:
                # #281：PyYAML 错误文本会回显出错行片段（远端 SKILL.md 的凭据 URL）——统一走诊断脱敏漏斗。
                logger.error("SKILL.md frontmatter YAML parse failed: %s", safe_exception_text(e))
                return {}
            return data if isinstance(data, dict) else {}
    return {}


def strip_skill_frontmatter(skill_md_text: str) -> str:
    """
    剥离 SKILL.md 头部 YAML frontmatter，返回正文 body（Agent 最终消费内容）/ Strip leading YAML
    frontmatter from SKILL.md, returning the body the Agent ultimately consumes。

    与 :func:`parse_skill_frontmatter` 同源行级定位（首尾 ``---``）：无 frontmatter / 无闭合 ``---``
    → 原样返回。剥离后正文 = 闭合 ``---`` 行之后的全部内容（保留原行尾，不额外 trim），故
    ``client:get_skill`` 铸造期与 ``client:get_blob`` 解析期对 SKILL.md 的「消费字节」基准一致
    （协议 ``blob-transfer.md`` §3 / 设计 §4.4「资源字节三处一致」）。
    Same line-level fence detection as :func:`parse_skill_frontmatter`; no frontmatter / no closing
    fence → returned unchanged. Body = everything after the closing ``---`` line (original line
    endings preserved, no extra trimming), so the get_skill mint and the get_blob resolve agree on
    the consumed bytes for SKILL.md.
    """
    if not skill_md_text.startswith("---"):
        return skill_md_text
    lines = skill_md_text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return skill_md_text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "".join(lines[i + 1 :])
    # 无闭合 fence → 视为无有效 frontmatter，原样返回（与 parse 一致）
    return skill_md_text


# ── 安全解包 / safe extraction ──────────────────────────────────────────────
def _resolved_member_target(dest: Path, member_name: str) -> Path:
    """
    归一化并校验归档成员落点仍在 ``dest`` 内（防 ``..`` / 绝对路径穿越）/ Anti-traversal member target。

    函数内对 ``dest`` 也 ``resolve()``，使不变量自洽——不依赖调用方传入已规范化路径（含 symlink 的 home 不误拒）。
    Resolves ``dest`` too so the invariant is self-contained (no reliance on a pre-canonicalized dest).
    """
    dest = dest.resolve()
    target = (dest / member_name).resolve()
    if target != dest and dest not in target.parents:
        raise SkillStagingError(f"archive member escapes staging dir: {member_name!r}")
    return target


def _copy_capped(src: Any, out: Any, already: int) -> int:
    """分块复制并累计校验解压上限（防 bomb）/ Chunked copy enforcing the cumulative extraction cap。"""
    total = already
    while True:
        chunk = src.read(1 << 16)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_EXTRACTED_BYTES:
            raise SkillStagingError(f"archive exceeds extracted size limit ({MAX_EXTRACTED_BYTES} bytes)")
        out.write(chunk)
    return total


def _extract_tar_gz(data: bytes, dest: Path) -> None:
    """安全解 ``tar.gz``：拒符号/硬链接、成员数上限、解压累计上限、逐成员校验落点 / Safe tar.gz extraction。"""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = tar.getmembers()
        if len(members) > MAX_ARCHIVE_MEMBERS:
            raise SkillStagingError(f"archive has too many members ({len(members)} > {MAX_ARCHIVE_MEMBERS})")
        extracted_bytes = 0
        for member in members:
            if member.issym() or member.islnk():
                raise SkillStagingError(f"archive contains link member (rejected): {member.name!r}")
            target = _resolved_member_target(dest, member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                fobj = tar.extractfile(member)
                if fobj is None:
                    continue
                with fobj as src, target.open("wb") as out:
                    extracted_bytes = _copy_capped(src, out, extracted_bytes)
            # 其它类型（设备/FIFO 等）一律忽略 / ignore device/fifo etc.


def _extract_zip(data: bytes, dest: Path) -> None:
    """
    安全解 ``zip``：成员数上限、解压累计上限、逐成员校验落点 / Safe zip extraction。

    注：Python ``zipfile`` **不**还原 zip 内的符号链接（写为普通文件），故无需 tar 那样的链接拒绝分支；
    落点校验已防穿越。Python zipfile does not restore in-zip symlinks, so no link-rejection branch is needed.
    """
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        if len(names) > MAX_ARCHIVE_MEMBERS:
            raise SkillStagingError(f"archive has too many members ({len(names)} > {MAX_ARCHIVE_MEMBERS})")
        extracted_bytes = 0
        for name in names:
            target = _resolved_member_target(dest, name)
            if name.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(name) as src, target.open("wb") as out:
                    extracted_bytes = _copy_capped(src, out, extracted_bytes)


def _reset_dir(dest: Path) -> None:
    """清空并新建目标目录（重物化幂等）/ Clear and recreate the dest dir (idempotent re-materialization)。"""
    if dest.exists() or dest.is_symlink():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)


# ── 三种 source 模式物化 / three materialization modes ──────────────────────
async def _default_archive_fetch(url: str) -> bytes:
    """默认归档拉取（aiohttp GET，流式累计上限防 OOM）/ Default archive fetch via aiohttp (size-capped stream)。"""
    import aiohttp

    chunks: list[bytes] = []
    total = 0
    async with aiohttp.ClientSession() as session, session.get(url) as resp:
        resp.raise_for_status()
        async for chunk in resp.content.iter_chunked(1 << 16):
            total += len(chunk)
            if total > MAX_ARCHIVE_DOWNLOAD_BYTES:
                raise SkillStagingError(f"archive exceeds download size limit ({MAX_ARCHIVE_DOWNLOAD_BYTES} bytes)")
            chunks.append(chunk)
    return b"".join(chunks)


def _materialize_mounted(meta: dict[str, Any], dest: Path) -> None:
    """mounted：复制 ``_meta.mount_dir`` 本地目录树进 staging（自包含，不留符号链接）。"""
    mount_dir = meta.get("mount_dir")
    if not mount_dir or not isinstance(mount_dir, str):
        raise SkillStagingError("mounted source missing 'mount_dir'")
    src = Path(mount_dir)
    if not src.is_dir():
        raise SkillStagingError(f"mounted source dir not found: {mount_dir!r}")
    _reset_dir(dest)
    # symlinks=False：复制内容而非符号链接，确保 staging 自包含、沙箱 realpath 不外逃
    shutil.copytree(src, dest, dirs_exist_ok=True, symlinks=False)


async def _materialize_archive(meta: dict[str, Any], dest: Path, fetch: ArchiveFetcher) -> None:
    """archive：拉取 → 校验 sha256（若声明）→ 按格式安全解包。"""
    uri = meta.get("archive_uri")
    fmt = meta.get("archive_format")
    if not uri or not isinstance(uri, str):
        raise SkillStagingError("archive source missing 'archive_uri'")
    if fmt not in ("tar.gz", "zip"):
        raise SkillStagingError(f"unsupported archive_format: {fmt!r} (expect 'tar.gz' | 'zip')")
    data = await fetch(uri)
    if len(data) > MAX_ARCHIVE_DOWNLOAD_BYTES:
        raise SkillStagingError(f"archive exceeds download size limit ({len(data)} > {MAX_ARCHIVE_DOWNLOAD_BYTES} bytes)")
    expected_sha = meta.get("archive_sha256")
    if expected_sha:
        actual = hashlib.sha256(data).hexdigest()
        if actual.lower() != str(expected_sha).lower():
            raise SkillStagingError(f"archive sha256 mismatch: expected {expected_sha}, got {actual}")
    _reset_dir(dest)
    if fmt == "tar.gz":
        _extract_tar_gz(data, dest)
    else:
        _extract_zip(data, dest)


def _content_bytes(content: TextResourceContents | BlobResourceContents) -> bytes:
    """把单个资源内容块还原为字节 / Decode a resource content item to bytes。"""
    if isinstance(content, TextResourceContents):
        return content.text.encode("utf-8")
    # BlobResourceContents.blob 为 base64 字符串
    return base64.b64decode(content.blob)


# #317：单子资源 ``resources/read`` 的上界。MCP ClientSession 无读超时——一个挂死的 server
# 不能永久占住刷新单飞锁（验收「不出现永久阻塞」）。超时按物化失败处理：只删临时目录。
_MATERIALIZE_READ_TIMEOUT = 30.0


async def _materialize_resources(
    read_resource: Callable[[str], Awaitable[ReadResourceResult]],
    root_uri: str,
    sub_resources: Sequence[Resource],
    dest: Path,
) -> None:
    """resources：逐个 ``resources/read`` 子资源，按相对路径安全写入 staging。"""
    _reset_dir(dest)
    root_path = _uri_path(root_uri)
    wrote_any = False
    for res in sub_resources:
        sub_uri = str(res.uri)
        rel = _uri_path(sub_uri)[len(root_path) + 1 :]  # 去掉 "<root_path>/" 前缀
        if not rel:
            continue
        target = _resolved_member_target(dest, rel)
        result = await asyncio.wait_for(read_resource(sub_uri), timeout=_MATERIALIZE_READ_TIMEOUT)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as out:
            for content in result.contents:
                out.write(_content_bytes(content))
        wrote_any = True
    if not wrote_any:
        raise SkillStagingError(f"resources-mode SKILL has no sub-resources under {root_uri!r}")


# ── URI 辅助 / uri helpers ──────────────────────────────────────────────────
def _uri_path(uri: str) -> str:
    """``skill://host/a/b`` → ``a/b``（host 之后的路径，无前导 ``/``）。"""
    rest = uri[len(SKILL_URI_PREFIX) :] if uri.startswith(SKILL_URI_PREFIX) else uri
    _, _, path = rest.partition("/")
    return path


def _uri_leaf(uri: str) -> str:
    """SKILL 根 URI 的首路径段（provisional staging 目录名）/ first path segment of a SKILL root URI。"""
    path = _uri_path(uri)
    return path.split("/", 1)[0] if path else ""


def _is_under(uri: str, root_uri: str) -> bool:
    """真前缀归属：``uri`` 位于 ``root_uri`` 之下（以 ``root_uri + "/"`` 为界，全 URI 串口径）。"""
    return uri.startswith(root_uri + "/")


def _partition_roots(resources: Sequence[Resource]) -> tuple[list[Resource], dict[str, str]]:
    """
    把单 server 全量 skill:// 资源切分为「根」与「被覆盖者」（#188：URI 前缀归属优先于 _meta.source）。

    带 ``_meta.source`` ∈ ``_MCP_SOURCE_MODES`` 者先全量收集为候选；候选间按真前缀
    :func:`_is_under`（与 resources 子资源过滤同一谓词）判定覆盖——被覆盖者从根集合排除：
    其 meta 是 provider 在非根资源上的多余声明，物化 / 注册一律跳过，日志降级由调用方负责。
    最长前缀 = 立即父（嵌套链经逐条 DEBUG 可重建）。
    覆盖者须为有效根（``_uri_leaf`` 非空）：leaf-less 候选自身走调用方既有 ERROR 分支，
    不得静默吞掉其名下的合法根。无 ``source`` 的资源不是候选、不覆盖别人、也不被排除
    （仍由覆盖者按 resources 模式作为普通子资源物化）。
    保持 candidates 原相对顺序（``seen_this_run`` 先到者语义依赖此序）。

    :return: ``(roots, covered)``——根列表（保序）与被覆盖映射 ``{被覆盖 URI: 覆盖者 URI}``。
    """
    candidates = [
        res
        for res in resources
        if dict(getattr(res, "meta", None) or {}).get("source") in _MCP_SOURCE_MODES
    ]
    covered: dict[str, str] = {}
    for res in candidates:
        uri = str(res.uri)
        coverer: str | None = None
        for other in candidates:
            other_uri = str(other.uri)
            if other_uri == uri or not _uri_leaf(other_uri):
                continue
            if _is_under(uri, other_uri) and (coverer is None or len(other_uri) > len(coverer)):
                coverer = other_uri
        if coverer is not None:
            covered[uri] = coverer
    return [r for r in candidates if str(r.uri) not in covered], covered


# ── A2CSkillRef 合成 / ref construction ─────────────────────────────────────
def _apply_frontmatter_optional_fields(ref: A2CSkillRef, frontmatter: dict[str, Any]) -> None:
    """
    把 frontmatter 派生的**可选**字段写入 ref（三源共用）/ Apply frontmatter-derived optional fields。

    ``license`` / ``compatibility`` / ``allowed-tools`` / ``tags`` / ``metadata`` 的语义不分源；``name`` / ``source`` /
    ``path`` / ``description`` / ``version`` 由各源各自填（语义不同，见 :func:`_build_ref` / :func:`_build_user_ref`）。
    """
    if frontmatter.get("license") is not None:
        ref["license"] = str(frontmatter["license"])
    if frontmatter.get("compatibility") is not None:
        ref["compatibility"] = str(frontmatter["compatibility"])
    allowed = frontmatter.get("allowed-tools", frontmatter.get("allowed_tools"))
    if allowed is not None:
        ref["allowed_tools"] = [str(t) for t in allowed] if isinstance(allowed, (list, tuple)) else [str(allowed)]
    # tags 纯透传不校验（skill.md §1.5）：严格 list[str] 才填 ref；畸形（含 None）→ 省略 + DEBUG，
    # SKILL 照常注册。**勿照抄 allowed-tools 的强制规范化**——tags 无键时响应键整个缺席（非 null）。
    if "tags" in frontmatter:
        tags = frontmatter["tags"]
        if isinstance(tags, list) and all(isinstance(t, str) for t in tags):
            ref["tags"] = tags
        else:
            logger.debug(
                "frontmatter 'tags' is not list[str] (%r); field omitted, SKILL still registers (skill.md §1.5)",
                tags,
            )
    if isinstance(frontmatter.get("metadata"), dict):
        ref["skill_metadata"] = frontmatter["metadata"]


def _build_ref(
    name: str,
    bundle_id: str,
    frontmatter: dict[str, Any],
    meta: dict[str, Any],
    path: Path,
    uri: str,
) -> A2CSkillRef:
    """从已合成 ``name`` + frontmatter + ``_meta`` 组装 A2CSkillRef / Assemble A2CSkillRef from precomputed name + frontmatter。"""
    ref: A2CSkillRef = {
        "name": name,
        # source 与 name 同头，server 部分统一取 bundle_id（skill.md §1.2）——Agent 据此把一条 SKILL
        # 关联回 get_config.servers / get_resources.mcp_server 里的同一 A2C server。
        "source": f"mcp:{bundle_id}",
        "uri": uri,
        "path": str(path),
        "description": str(frontmatter["description"]),
    }
    _apply_frontmatter_optional_fields(ref, frontmatter)
    version = meta.get("version")
    if version is not None:
        ref["version"] = str(version)
    return ref


# ── 编排 / orchestration ────────────────────────────────────────────────────
@dataclass(frozen=True)
class StageMcpSkillsResult:
    """一轮 mcp 源物化的结构化结果（#317）。

    Attributes:
        registered: 本轮成功注册（或刷新）的 name 列表（旧 API 的返回值）。
        registered_by_source: 每个来源成功注册的 name（供 present/absent 对账）。
        skipped_sources: 因 ``source_guard`` 失配而整源跳过的 bundle_id。
        failed_uris: 根级物化/收尾失败的 root URI——调用方须保留这些 URI 对应的既有 active ref
            （瞬时失败不得误孤儿，且旧包未被破坏）。**例外**（#323 fail-closed）：换入失败且备份回滚
            也失败时旧包已不在 final，该 name 的 ref 已被本模块立即 unregister，`保留` 对其为 no-op。
        failed_by_source: #317 B：按 bundle_id 定位的失败明细 ``(root_uri, 脱敏短因由)``。
            ``source_guard`` 翻转为 SUPERSEDED，不计入此字段（只保留在 ``failed_uris``）。
        dropped_by_source: #323：因「换入 + 回滚双失败（旧版丢失）」被立即 unregister 的 name
            （按 bundle_id）；调用方应并入 removed 记账（结构化报告不得漏报实际消失的技能）。
    """

    registered: list[str]
    registered_by_source: dict[str, list[str]]
    skipped_sources: set[str]
    failed_uris: set[str]
    failed_by_source: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    dropped_by_source: dict[str, list[str]] = field(default_factory=dict)


async def stage_mcp_skills(
    manager: Any,
    registry: SkillRegistry,
    home: Path,
    *,
    bundle_id: str | None = None,
    archive_fetch: ArchiveFetcher | None = None,
) -> list[str]:
    """
    枚举并物化 mcp 源 SKILL，注册进 Registry / Enumerate, materialize and register mcp-source SKILLs。

    兼容入口：返回 name 列表（旧签名）。需要 per-source 对账/守卫时用 :func:`stage_mcp_skills_ex`。

    :param manager: 提供 ``list_skill_resources(bundle_id)`` 与 ``read_resource(bundle_id, uri)`` 的 MCP 管理器。
    :param registry: 目标 :class:`SkillRegistry`。
    :param home: SKILL Home 绝对根（见 :mod:`~a2c_smcp.computer.skills.home`）。
    :param bundle_id: 若提供仅物化该 server（ResourceListChanged 单 server 重物化）；否则全部活跃 server。
    :param archive_fetch: 归档拉取替身（默认 aiohttp）；便于测试注入。
    :return: 成功注册（或刷新）的 SKILL name 列表 / names successfully registered (or refreshed).
    """
    result = await stage_mcp_skills_ex(
        manager,
        registry,
        home,
        bundle_id=bundle_id,
        archive_fetch=archive_fetch,
    )
    return result.registered


async def stage_mcp_skills_ex(
    manager: Any,
    registry: SkillRegistry,
    home: Path,
    *,
    listing: SkillResourceEnumeration | None = None,
    bundle_id: str | None = None,
    source_guard: Callable[[str], bool] | None = None,
    archive_fetch: ArchiveFetcher | None = None,
) -> StageMcpSkillsResult:
    """枚举并物化 mcp 源 SKILL（#317 结构化入口）。

    - ``listing`` 缺省时经 :meth:`SkillResourceEnumeration.from_manager` 获取（旧 manager 自动回退）。
    - ``source_guard``（同步、每来源调用）：物化前与**每个 SKILL 注册前**各判一次；失配即整源丢弃
      （不注册、不对账、不记 discovered），杜绝 stop/restart 后旧代际结果复活。
    - **原子物化**：先写 ``.staging-<run>-<leaf>``，成功后 ``final → .old-<run>`` → ``work → final``
      → 删旧；失败只删 work，**旧包与旧 registry 不动**（``failed_uris`` 供调用方保留旧 ref）。
      **例外**（#323 fail-closed）：``work → final`` 与备份回滚**双失败**时旧包滞留 ``.old-*``、
      ``final`` 缺失 → 立即 unregister 该 name（记入 ``dropped_by_source``），不保留悬空 active ref。
    """
    fetch = archive_fetch or _default_archive_fetch
    if listing is None:
        listing = await SkillResourceEnumeration.from_manager(manager, bundle_id)
    pairs: list[tuple[str, Resource]] = listing.pairs

    by_server: dict[str, list[Resource]] = defaultdict(list)
    for bid, res in pairs:
        by_server[bid].append(res)

    registered: list[str] = []
    registered_by_source: dict[str, list[str]] = {}
    skipped_sources: set[str] = set()
    failed_uris: set[str] = set()
    # #317 B：按 bundle 的失败明细（uris 保持 raw 供对账匹配；message 在记录点单次脱敏）。
    failed_by_source: dict[str, list[tuple[str, str]]] = defaultdict(list)
    # #323：按 bundle 的「旧版丢失 → fail-closed unregister」name 记账（供调用方并入 removed 报告）。
    dropped_by_source: dict[str, list[str]] = {}
    seen_this_run: set[str] = set()  # 本 run 已处理的合成 name，用于真冲突检测（§1.5 保留先到者）
    # 循环变量刻意用 `bid` 而非 `bundle_id`：后者是本函数形参（单 server 过滤器），同名重绑定会让
    # 循环后任何对形参的读取静默拿到「最后一个 server 的 id」。
    for bid, resources in by_server.items():
        # bid = manager 身份键，同时即 SKILL ``<server>`` 段与磁盘路径分组键（skill.md §1.3）。
        # display ``name`` 纯展示、允许碰撞、永不做键——不参与此处任何构造。
        if source_guard is not None and not source_guard(bid):
            logger.info("bundle %s changed mid-refresh (guard rejected); skipping source", bid)
            skipped_sources.add(bid)
            continue
        # 清理本进程上次崩溃遗留的临时目录（单写者假设：同一 SKILL Home 由单个 Computer 刷新）。
        _cleanup_staging_residue(home, bid)
        # #188：先按 URI 前缀归属切分——被其他根覆盖的资源（provider 在非根资源上多声明了
        # _meta.source）不再走根物化路径，日志降级（归属判断优先于 meta 判断）。
        roots, covered = _partition_roots(resources)
        dropped_this_source: set[str] = set()
        if covered:
            logger.warning(
                "bundle %s: %d skill:// resource(s) declared as SKILL roots are covered by other roots "
                "(provider-declared _meta.source on non-root resources); root materialization skipped",
                bid,
                len(covered),
            )
            for uri, coverer in covered.items():
                logger.debug(
                    "bundle %s: skill resource %s covered by skill resource %s (immediate parent); skipping",
                    bid,
                    sanitize_path_for_diagnostics(uri),
                    sanitize_path_for_diagnostics(coverer),
                )
        source_names: list[str] = []

        def _record_failure(uri: str, reason: str, _bid: str = bid) -> None:
            failed_by_source[_bid].append((uri, reason))

        for res in roots:
            meta = dict(getattr(res, "meta", None) or {})
            mode = meta.get("source")  # _partition_roots 已保证 ∈ _MCP_SOURCE_MODES

            root_uri = str(res.uri)
            leaf = _uri_leaf(root_uri)
            if not leaf:
                logger.error(
                    "skill root URI has no path segment, skipped: %s",
                    sanitize_path_for_diagnostics(root_uri),
                )
                failed_uris.add(root_uri)
                failed_by_source[bid].append((root_uri, "skill root URI has no path segment"))
                continue

            # #317 原子物化：唯一 work 目录；失败不触碰既有 final 包。
            work = mcp_skill_dir(home, bid, f".staging-{uuid.uuid4().hex}-{leaf}")
            try:
                try:
                    if mode == "mounted":
                        _materialize_mounted(meta, work)
                    elif mode == "archive":
                        await _materialize_archive(meta, work, fetch)
                    else:  # resources
                        subs = [r for r in resources if _is_under(str(r.uri), root_uri)]
                        await _materialize_resources(partial(manager.read_resource, bid), root_uri, subs, work)
                except Exception as e:
                    # #263：与 plugin 级兜底同款——`exc_info=True` 的 traceback 由 logging 直接渲染、无法脱敏。
                    logger.error(
                        "materialize failed for %s (mode=%s): %s\n%s",
                        sanitize_path_for_diagnostics(root_uri),
                        mode,
                        safe_exception_text(e),
                        sanitize_text_for_diagnostics(
                            redact_git_urls_in_text(
                                "".join(traceback.format_exception(type(e), e, e.__traceback__))
                            )
                        ),
                    )
                    failed_uris.add(root_uri)  # 旧包保持原样 → 调用方保留既有 active ref
                    failed_by_source[bid].append(
                        (root_uri, f"materialize failed (mode={mode}): {safe_exception_text(e)}")
                    )
                    continue

                name = _finalize_and_register(
                    bid,
                    meta,
                    work,
                    root_uri,
                    home,
                    registry,
                    seen_this_run,
                    source_guard=source_guard,
                    failed_uris=failed_uris,
                    record_failure=_record_failure,
                    dropped_names=dropped_this_source,
                )
                if name is not None:
                    registered.append(name)
                    source_names.append(name)
            finally:
                # CancelledError 不属 Exception：取消落在物化 await 上也必须清掉 `.staging-*`
                # （成功换入后 work 已不存在，rmtree 是 no-op）。
                shutil.rmtree(work, ignore_errors=True)
        if source_names:
            registered_by_source[bid] = source_names
        if dropped_this_source:
            dropped_by_source[bid] = sorted(dropped_this_source)
    return StageMcpSkillsResult(
        registered=registered,
        registered_by_source=registered_by_source,
        skipped_sources=skipped_sources,
        failed_uris=failed_uris,
        failed_by_source=dict(failed_by_source),
        dropped_by_source=dict(dropped_by_source),
    )


def _cleanup_staging_residue(home: Path, bundle_id: str) -> None:
    """清理 ``.staging-*`` 并**自愈**两段 rename 的崩溃残留（best-effort）。

    ``_swap_into_place`` 先 ``final → .old-<run>-<final>`` 再 ``work → final``；若进程在两段之间被杀
    （或回滚失败），``final`` 缺失而唯一旧包滞留在 ``.old-*``。此处按 final 名分组、按 mtime 新→旧：
    - ``final`` 缺失 → 把**最新**备份 rename 回 final（恢复），其余备份删除；
    - ``final`` 已存在 → 删除全部遗留备份（已被更新包取代）。

    #323：回滚失败时 registry 侧的旧 ref 已由调用方立即 unregister（fail-closed）；本函数只负责把
    磁盘备份自愈回 final，**不再**承诺「下一轮自愈注册」——重新声明且物化成功才会重新入册。

    只处理 ``.old-<32hex>-<final>`` 形状；其余目录不碰。单写者假设（同一 SKILL Home 由单个 Computer
    刷新；多 Computer 共享 home 的磁盘隔离不在 #317 范围）。
    """
    bid_dir = home / SOURCE_MCP / bundle_id
    if not bid_dir.is_dir():
        return
    backups: dict[str, list[Path]] = defaultdict(list)
    for child in bid_dir.iterdir():
        if not child.is_dir():
            continue
        if child.name.startswith(".staging-"):
            shutil.rmtree(child, ignore_errors=True)
            continue
        match = re.fullmatch(r"\.old-([0-9a-f]{32})-(.+)", child.name)
        if match:
            backups[match.group(2)].append(child)
    for final_name, paths in backups.items():
        final = bid_dir / final_name
        try:
            paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:  # pragma: no cover — stat 失败时保持原序
            pass
        if final.exists():
            for stale in paths:
                shutil.rmtree(stale, ignore_errors=True)
            continue
        try:
            paths[0].rename(final)
        except OSError as e:  # pragma: no cover — 恢复失败留待下次
            logger.warning(
                "failed to recover swap residue %s -> %s: %s",
                sanitize_path_for_diagnostics(str(paths[0])),
                sanitize_path_for_diagnostics(str(final)),
                safe_exception_text(e),
            )
            continue
        for stale in paths[1:]:
            shutil.rmtree(stale, ignore_errors=True)


def _swap_into_place(work: Path, final: Path) -> None:
    """把已完成的 work 包原子换入 final（POSIX 同文件系统两段 rename）。

    ``final`` 已存在时先改名为 ``.old-<run>``；work→final 失败则回滚。成功后删除旧包。
    若回滚也失败，``final`` 缺失、旧包滞留 ``.old-*``——调用方（:func:`_finalize_and_register`）
    必须据此丢弃 registry 旧 ref（#323 fail-closed）；磁盘备份仍由 ``_cleanup_staging_residue`` 后续自愈。
    """
    if work == final:
        return
    final.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if final.exists():
        backup = final.with_name(f".old-{uuid.uuid4().hex}-{final.name}")
        final.rename(backup)
    try:
        work.rename(final)
    except Exception:
        if backup is not None and not final.exists():
            backup.rename(final)
        raise
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)


def _finalize_and_register(
    bundle_id: str,
    meta: dict[str, Any],
    staged: Path,
    root_uri: str,
    home: Path,
    registry: SkillRegistry,
    seen_this_run: set[str],
    *,
    source_guard: Callable[[str], bool] | None = None,
    failed_uris: set[str] | None = None,
    record_failure: Callable[[str, str], None] | None = None,
    dropped_names: set[str] | None = None,
) -> str | None:
    """读 frontmatter → 真冲突拒绝（落盘前）→ 注册前代际复核 → 原子换入 → register/update。

    失败返回 ``None``；若失败发生在换入前，work 目录被删除、旧包不动。``source_guard`` 在**同步注册
    提交前**再判一次：staging 期间 stop/restart 换代会在这里被拦下（不注册、不复活）。
    ``record_failure``（#317 B）记录 ``(root_uri, 短因由)``；guard 翻转属 SUPERSEDED，只进
    ``failed_uris`` 不调 ``record_failure``。``dropped_names``（#323）：换入 + 回滚双失败（旧版丢失）
    而实际被 unregister 的 name 记入该集合，供调用方并入 ``skills_removed``。
    """

    def _fail(reason: str | None = None) -> None:
        shutil.rmtree(staged, ignore_errors=True)
        if failed_uris is not None:
            failed_uris.add(root_uri)
        if reason is not None and record_failure is not None:
            record_failure(root_uri, reason)

    skill_md = staged / SKILL_MD
    if not skill_md.is_file():
        logger.error(
            "staged SKILL missing %s, skipped: %s", SKILL_MD, sanitize_path_for_diagnostics(root_uri)
        )
        _fail(f"staged SKILL missing {SKILL_MD}")
        return None

    try:
        frontmatter = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as e:
        # #263：单 SKILL 失败隔离——读取/解码异常只跳过该 SKILL，不得中止整个 run。
        logger.error(
            "SKILL.md unreadable, skipped: %s (%s)",
            sanitize_path_for_diagnostics(root_uri),
            safe_exception_text(e),
        )
        _fail(f"SKILL.md unreadable: {safe_exception_text(e)}")
        return None
    if not frontmatter.get("name") or not frontmatter.get("description"):
        logger.error(
            "SKILL.md frontmatter missing required 'name'/'description', skipped: %s",
            sanitize_path_for_diagnostics(root_uri),
        )
        _fail("SKILL.md frontmatter missing required 'name'/'description'")
        return None

    try:
        name = synthesize_mcp_name(bundle_id, str(frontmatter["name"]))
    except SkillNameError as e:
        logger.error(
            "skill name synthesis failed, skipped: %s (%s)",
            sanitize_path_for_diagnostics(root_uri),
            sanitize_text_for_diagnostics(e.reason),
        )
        _fail(f"skill name synthesis failed: {sanitize_text_for_diagnostics(e.reason)}")
        return None

    # 真冲突（本 run 内两个不同 SKILL 合成同 name）必须在 rename 落盘前拒绝——否则会覆盖先到者的磁盘文件。
    # §1.5「拒绝第二注册者、保留先到者」；区别于 register/update 分流：跨 run 既存同一 SKILL 才走 update（刷新/孤儿恢复）。
    if name in seen_this_run:
        logger.error(
            "duplicate synthesized SKILL name within staging run (collision), keeping first: %s (%s)",
            redact_git_urls_in_text(name),
            sanitize_path_for_diagnostics(root_uri),
        )
        _fail("duplicate synthesized SKILL name within staging run")
        return None
    seen_this_run.add(name)

    # #317：同步注册提交前再做一次代际复核——staging 期间 stop/restart 换代 ⇒ 丢弃本包。
    if source_guard is not None and not source_guard(bundle_id):
        logger.info(
            "bundle %s changed before register; discarding staged skill %s",
            bundle_id,
            redact_git_urls_in_text(name),
        )
        _fail()  # 代际翻转 = SUPERSEDED，不记物化失败
        return None

    # 包根目录名校正为 frontmatter.name（skill.md §4）；原子换入，失败不破坏旧包。
    final = mcp_skill_dir(home, bundle_id, str(frontmatter["name"]))
    try:
        _swap_into_place(staged, final)
    except Exception as e:
        if not final.exists():
            # #323 fail-closed（对齐 rust-sdk ``old_version_lost``）：换入失败且备份回滚也失败 ⇒ final
            # 缺失、旧包滞留 ``.old-*`` —— registry 里的旧 ref 已悬空（get_skill / read 指向不存在的
            # 路径），必须立即移除。以文件系统真值为判据，不新增异常类型。合成名 ``mcp:<bundle_id>:<skill>``
            # 构造上不碰撞（naming.py：bundle_id 原样入段、同 Computer 内唯一），故按 name 直接 unregister
            # 与 rust 一致，不会误删其它 source 的 ref。
            logger.error(
                "atomic swap failed and previous package is gone for %s; dropping registered skill %s (%s)",
                sanitize_path_for_diagnostics(root_uri),
                redact_git_urls_in_text(name),
                safe_exception_text(e),
            )
            if registry.unregister(name) and dropped_names is not None:
                dropped_names.add(name)
        else:
            # 回滚成功（或旧包本就存在）：包仍是上一完整版本 → 保留既有 ref（瞬时失败不误删）。
            logger.error(
                "atomic swap failed for %s (%s); keeping previous package",
                sanitize_path_for_diagnostics(root_uri),
                safe_exception_text(e),
            )
        _fail(f"atomic swap failed: {safe_exception_text(e)}")
        return None

    ref = _build_ref(name, bundle_id, frontmatter, meta, final, root_uri)
    # 本 run 已 seen 去重；此处 name in registry 必为跨 run 既存的同一 SKILL → update（刷新/孤儿恢复）
    ok = registry.register_or_update(ref)
    if not ok:
        # 跨源冲突 / 校验失败：包已换入但未注册；保留既有 ref（若有）并报告该 URI。
        _fail("registry refused registration (name conflict or invalid ref)")
        return None
    return name


# ── user 源 DropIn（就地发现，不 staging）/ user-source in-place DropIn ────────
def _iter_user_skill_dirs(root: Path) -> Iterator[Path]:
    """
    枚举发现根下的 SKILL 目录 / Yield ``<root>/<skill>/`` whose ``<skill>/SKILL.md`` exists（根下**一级**）。

    只扫根下一级（``iterdir``，O(顶层条目)）：子目录含直接 ``SKILL.md`` → 即一个 SKILL，**不再深入其包内**
    （包内 scripts/、assets/ 等附属文件不递归遍历——避免大包性能开销与 symlink 打转）。无直接 ``SKILL.md``
    的「wrapper 目录」（异常摆放）→ 仅对其补扫深层 ``SKILL.md`` 记 DEBUG 忽略（深于一级，user 源单段命名、
    不嵌套，对齐 watcher §8.3）。``sorted`` 保证同根内确定序（WARN 可复现）。
    """
    if not root.is_dir():
        return
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            if child.name == SKILL_MD:  # 根下直接的 <root>/SKILL.md（无 <skill>/ 包装）→ 非发现单元
                logger.debug(
                    "user DropIn ignoring SKILL.md directly under root (not in a skill dir): %s",
                    sanitize_value_for_diagnostics(str(child)),
                )
            continue
        if (child / SKILL_MD).is_file():
            yield child  # 一级 SKILL 包，不深入其内部
        else:
            # wrapper 目录无直接 SKILL.md：补扫深层 SKILL.md 仅为记 DEBUG（不进入有效包，故仅扫此异常分支）
            for deeper in sorted(child.rglob(SKILL_MD)):
                logger.debug(
                    "user DropIn ignoring SKILL.md not at one-level depth under %s: %s",
                    sanitize_value_for_diagnostics(str(root)),
                    sanitize_value_for_diagnostics(str(deeper)),
                )


def _build_user_ref(name: str, skill_dir: Path) -> A2CSkillRef | None:
    """
    读就地 ``SKILL.md`` frontmatter 组装 user 源 A2CSkillRef / Build a user-source ref from in-place SKILL.md。

    ``source="user"``、**无 ``uri``**（协议表面 user 源不带 ``skill://``）；``path`` = 就地包根（**不复制**）。
    缺 ``description`` / SKILL.md 不可读 → 记 ERROR + ``None``（跳过该 SKILL）。``frontmatter.name`` 与
    目录 basename 不一致 → DEBUG（basename 权威，就地不可改名）。

    **无 ``version``**：SKILL.md frontmatter 恰好 7 字段（name/description/license/compatibility/tags/metadata/
    allowed-tools，marketplace SKILL v1 §3），不含 version（协议 skill.md §6 / 设计 §1.2）；``version`` 仅来自
    manifest——mcp 取自 ``_meta``、marketplace 取自 plugin.json/entry，而 user 源无任何 manifest，故 user SKILL
    不带 version。``tags`` 纯透传不校验（skill.md §1.5）。
    """
    skill_md = skill_dir / SKILL_MD
    try:
        text = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        logger.error(
            "user SKILL %r SKILL.md unreadable, skipped: %s (%s)",
            redact_git_urls_in_text(name),
            sanitize_value_for_diagnostics(str(skill_md)),
            safe_exception_text(e),
        )
        return None
    frontmatter = parse_skill_frontmatter(text)
    if not frontmatter.get("description"):
        logger.error(
            "user SKILL %r frontmatter missing required 'description', skipped: %s",
            redact_git_urls_in_text(name),
            sanitize_value_for_diagnostics(str(skill_md)),
        )
        return None
    fm_name = frontmatter.get("name")
    if fm_name and str(fm_name) != name:
        logger.debug(
            "user SKILL dir basename %r != frontmatter.name %r; basename is authoritative (in-place addressing)",
            redact_git_urls_in_text(name),
            sanitize_value_for_diagnostics(str(fm_name)),
        )
    ref: A2CSkillRef = {
        "name": name,
        "source": SOURCE_USER,
        "path": str(skill_dir.resolve()),
        "description": str(frontmatter["description"]),
    }
    _apply_frontmatter_optional_fields(ref, frontmatter)
    return ref


def stage_user_skills(
    registry: SkillRegistry,
    home: Path,
) -> list[str]:
    """
    枚举 user 源 DropIn 并注册进 Registry（**就地发现、不复制**）/ Discover user-source DropIn skills in place。

    扫描 ``<home>/user/``（#116 起仅 home 单根；workdir 维度 SKILL 已下沉 MCP 服务经 ``skill://`` 承载）；
    发现单元 ``<root>/<skill>/SKILL.md``（根下一级），name = 目录 basename（单段裸名）。

    :param registry: 目标 :class:`SkillRegistry`。
    :param home: SKILL Home 绝对根（见 :mod:`~a2c_smcp.computer.skills.home`）。
    :return: 本次发现并成功注册/刷新的 SKILL name 列表 / discovered & registered names（供 reconciler/watcher diff 孤儿）。
    """
    winners: dict[str, A2CSkillRef] = {}  # name → ref（单根下 basename 唯一，无跨根遮蔽）
    for skill_dir in _iter_user_skill_dirs(user_dropin_root(home).resolve()):
        basename = skill_dir.name
        try:
            name = synthesize_user_name(basename)  # 校验严格 kebab（§1.5 失败不入册）
        except SkillNameError as e:
            # #281：不可信的只有 basename（scp-like / userinfo / 控制字符 / query 尾部）；parent 是可信落点。
            # parent 走 path 轴（段级遮蔽、保留其余部分）；basename 走 **segment 漏斗**（单值漏斗 + path 轴：
            # basename 无分隔符，path-token 谓词不触发 `?`/`#` 遮蔽，须复合才能遮尾部）——
            # 若整条走单值漏斗，`…/build:2024/alice@corp/…` 这类普通路径会被整串遮掉、ERROR 行失去定位。
            # 不裸传 Path；reason 走单值漏斗（今天是固定文案，属潜伏口）。
            logger.error(
                "user DropIn skill dir name invalid, skipped: %s (%s)",
                f"{sanitize_path_for_diagnostics(str(skill_dir.parent))}{os.sep}"
                f"{sanitize_segment_for_diagnostics(skill_dir.name)}",
                sanitize_value_for_diagnostics(e.reason),
            )
            continue
        ref = _build_user_ref(name, skill_dir)
        if ref is None:
            continue
        winners[name] = ref

    registered: list[str] = []
    for name, ref in winners.items():
        # 跨 run 既存（active 或 orphan）→ update（刷新 / 孤儿恢复）；否则 register。
        if registry.register_or_update(ref):
            registered.append(name)
    return registered


# ── marketplace 源 git staging（#61）/ marketplace-source git staging ──────────
# 仓库定位变量（#296）：宿主导出它们会让 git 无视 argv 里的目标仓库（``git -C <dest>`` / clone 落点），
# 把 hook 仓库的 HEAD 记成 marketplace commitSha，甚至操作错仓库。实例 env **显式**提供才保留。
_GIT_REPO_LOCATING_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)


def _git_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """
    构造非交互 git 环境 / Build a non-interactive git environment（design §2.2）。

    强制 ``GIT_TERMINAL_PROMPT=0`` + ``GIT_ASKPASS=""`` 禁用凭证交互提示；``GIT_SSH_COMMAND`` 确保带
    ``-oBatchMode=yes`` 让 SSH 在缺凭证时**立即失败**（而非挂起等待密码）——失败后由
    :func:`_git_clone_with_fallback` 走 SSH→HTTPS 回退。

    #296：实例 ``env`` 可能是**部分**映射（只注入 XDG/HOME 等），子进程环境必须与 ambient 合并，否则 git
    丢 ``PATH`` / ``SSH_AUTH_SOCK`` / ``HTTPS_PROXY`` 等；settings 解析仍只使用调用方给的那份 env。
    合并后**剥除 ambient 的仓库定位变量**（``GIT_DIR`` 等）——除非实例 env 显式提供；否则 ``git -C`` /
    clone 目标会被 hook 仓库覆盖。基于 ``{**os.environ, **env}`` 派生，不污染调用方环境。
    """
    explicit = env or {}
    base: dict[str, str] = {**os.environ, **explicit}
    for var in _GIT_REPO_LOCATING_VARS:
        if var in explicit:
            base[var] = explicit[var]
        else:
            base.pop(var, None)
    base["GIT_TERMINAL_PROMPT"] = "0"
    base["GIT_ASKPASS"] = ""
    # ambient 自带的 GIT_SSH_COMMAND 可能配了 passphrase key 且无 BatchMode → 会挂在 tty 上直到超时。
    ssh_cmd = base.get("GIT_SSH_COMMAND") or "ssh"
    if "-oBatchMode=yes" not in ssh_cmd:
        base["GIT_SSH_COMMAND"] = f"{ssh_cmd} -oBatchMode=yes"
    return base


async def _run_git(args: Sequence[str], *, timeout: float, env: Mapping[str, str] | None) -> str:
    """
    执行 ``git <args>`` 并返回 stdout / Run ``git`` capturing stdout（非零退出 / 超时 → :class:`SkillStagingError`）。

    用 ``create_subprocess_exec`` 显式 argv（**不**经 shell，杜绝 url 注入）；超时 ``kill`` 并回收，
    避免遗留僵尸进程。仿 :func:`a2c_smcp.computer.inputs.cli_io.arun_command` 的超时姿态。
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_git_env(env),
        )
    except (UnicodeError, ValueError) as exc:
        # 孤立代理项 / NUL 等无法编码进 argv：包成 SkillStagingError，避免裸 UnicodeError 击穿
        # stage_marketplace_skills 的「只记日志、不抛」降级铁律（手编 ledger / JSON 转义可达）。
        raise SkillStagingError(redact_git_urls_in_text(f"git spawn failed: {exc}")) from None
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:  # pragma: no cover - 进程已退出
            pass
        await proc.wait()
        raise SkillStagingError(f"git {args[0] if args else ''} timed out after {timeout}s") from None
    if proc.returncode != 0:
        err = stderr.decode(errors="ignore").strip()
        # #261：异常消息同时含 argv（可能带 URL userinfo）与 git stderr（可能回显远端 URL 或缩写端点
        # ``user@host:``），先按本次 argv 的已知 URL 做 verbatim 替换，再走通用 token 级脱敏后抛出。
        detail = sanitize_git_text(f"git {' '.join(args)} failed (rc={proc.returncode}): {err}", args)
        raise SkillStagingError(detail)
    return stdout.decode(errors="ignore")


def _ssh_to_https(url: str) -> str | None:
    """
    SSH/scp-like URL → ``https://`` 回退候选 / Rewrite an ssh URL to its ``https`` fallback。

    ``ssh://[user@]host[:port]/path`` 与 scp-like ``user@host:path`` → ``https://host/path``；非 ssh 形态
    （已是 ``https`` / ``file://`` 等）→ ``None``（无回退）。design §2.2 SSH→HTTPS 回退。
    """
    u = url.strip()
    m = _SSH_SCHEME_RE.match(u)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    m = _SSH_SCP_LIKE_RE.match(u)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}"
    return None


async def _git_clone_with_fallback(
    clone_args: Sequence[str],
    url: str,
    dest: Path,
    *,
    timeout: float,
    env: Mapping[str, str] | None,
) -> None:
    """
    ``git clone`` 到 ``dest``（clone 与 url 之间插 ``clone_args`` flag），失败 SSH→HTTPS 回退 / Clone with fallback。

    ``dest`` 落盘前先 ``rmtree``（幂等、清半成品）；首次（原 url）失败且为 ssh 形态 → 改写 https 重试一次。
    """
    shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        await _run_git(["clone", *clone_args, "--", url, str(dest)], timeout=timeout, env=env)
        return
    except SkillStagingError as first:
        https = _ssh_to_https(url)
        if https is None or https == url:
            raise
        logger.warning(
            "git clone %s failed (%s); retrying via HTTPS %s",
            git_url_for_display(url),
            redact_git_urls_in_text(str(first)),
            git_url_for_display(https),
        )
        shutil.rmtree(dest, ignore_errors=True)
        await _run_git(["clone", *clone_args, "--", https, str(dest)], timeout=timeout, env=env)


async def _git_clone_marketplace(url: str, dest: Path, *, timeout: float, env: Mapping[str, str] | None) -> None:
    """marketplace catalog ``git clone --depth 1``（无 ref/sha，GitSource 仅 url）/ Shallow-clone the catalog。"""
    await _git_clone_with_fallback(["--depth", "1"], url, dest, timeout=timeout, env=env)


# marketplace 目录下的临时工作目录前缀（同 fs 的兄弟目录，名字不合严格 kebab ⇒ 不会被当成 marketplace）：
# `.staging-*` = 待提交的新 clone；`.trash-*` = 已换下的旧 clone（提交后锁外删除）。
_MARKETPLACE_STAGING_PREFIX = ".staging-"
_MARKETPLACE_TRASH_PREFIX = ".trash-"

# 崩溃残留清扫阈值：只清**足够旧**的临时目录，避免误删另一个进程正在进行中的 staging（clone 在锁外）。
_STALE_MARKETPLACE_TEMP_MAX_AGE = 86400.0


def _marketplace_work_parent(clone_dir: Path) -> Path:
    """marketplace 工作目录的父级（``<home>/marketplace``）/ Parent of a marketplace clone dir。"""
    return clone_dir.parent


def _new_marketplace_staging_dir(clone_dir: Path) -> Path:
    """在 marketplace 工作目录下分配一个待提交的 staging 目录 / Allocate a pending-clone dir。"""
    parent = _marketplace_work_parent(clone_dir)
    parent.mkdir(parents=True, exist_ok=True)
    return parent / f"{_MARKETPLACE_STAGING_PREFIX}{os.getpid()}-{uuid.uuid4().hex[:8]}"


def purge_stale_marketplace_temps(clone_dir: Path, *, max_age: float = _STALE_MARKETPLACE_TEMP_MAX_AGE) -> None:
    """
    清扫崩溃残留的 ``.staging-*`` / ``.trash-*``（best-effort）/ Best-effort sweep of stale temp dirs.

    只删 **mtime 早于 ``max_age``** 的条目：clone/提交在锁外进行，另一个进程正在进行中的 staging 目录
    不能被误删。失败静默（清理是卫生动作，不是正确性前提）。
    """
    parent = _marketplace_work_parent(clone_dir)
    try:
        entries = list(parent.iterdir())
    except OSError:
        return
    now = time.time()
    for entry in entries:
        if not entry.name.startswith((_MARKETPLACE_STAGING_PREFIX, _MARKETPLACE_TRASH_PREFIX)):
            continue
        try:
            # ``lstat``：按**链接自身**的 mtime 判龄，且断链（目标已不存在）也能走到下面的 unlink——
            # ``stat`` 会跟随链接并对断链抛 OSError，旧实现会让这类残留**永远清不掉**（#260 独立审查 🟡3）。
            if now - entry.lstat().st_mtime < max_age:
                continue
        except OSError:
            continue
        if entry.is_symlink():
            try:
                entry.unlink()
            except OSError:
                continue
        else:
            shutil.rmtree(entry, ignore_errors=True)


async def clone_marketplace_to_staging(
    url: str,
    clone_dir: Path,
    *,
    timeout: float = DEFAULT_GIT_TIMEOUT,
    env: Mapping[str, str] | None = None,
) -> Path:
    """
    clone 到 marketplace 工作目录下的 staging 目录（**不落最终落点**）/ Clone into a pending staging dir.

    #260 起 add / refresh 都先 clone 到 staging：只有清单名通过身份校验、且提交点锁内复核通过后，才由
    :func:`commit_marketplace_registration` 原子换入 ``<home>/marketplace/<name>``——拒绝时旧内容零损伤，
    失败时删 staging 即零残留。
    """
    pending = _new_marketplace_staging_dir(clone_dir)
    try:
        await _git_clone_marketplace(url, pending, timeout=timeout, env=env)
    except BaseException:
        # clone 失败 / 超时 / 取消 → 清掉半成品 staging，失败零残留（#260 独立审查 🟡3）。
        shutil.rmtree(pending, ignore_errors=True)
        raise
    return pending


async def _git_clone_plugin(spec: GitCloneSpec, dest: Path, *, timeout: float, env: Mapping[str, str] | None) -> Path:
    """
    克隆独立 plugin 源（``url``/``github``/``cnb``/``git-subdir``）→ 返回 plugin 根 / Clone a standalone plugin source。

    - ``sha`` 锁版本：``--filter=blob:none --no-checkout`` 全 refs blobless clone 后 ``checkout <sha>``（浅克隆
      无法精确命中任意 sha）；
    - ``git-subdir``（无 sha）：``--filter=tree:0 --sparse --depth 1``（按 design §2.2 / CC pluginLoader 链路）
      后 ``sparse-checkout set <subdir>``，plugin 根 = ``<clone>/<subdir>``；
    - 普通（无 sha 无 subdir）：``--depth 1 [--branch <ref>]``。
    SSH→HTTPS 回退由 :func:`_git_clone_with_fallback` 承担。

    .. note::
       ``sha``（``--filter=blob:none``）与 ``git-subdir``（``--filter=tree:0``）路径依赖远端支持 partial clone
       （``uploadpack.allowFilter``）。不支持的自建 / 部分 CNB 服务器会 clone 失败——由上层
       :func:`stage_marketplace_skills` 走失败降级（记 ERROR、该 plugin 不入册、不阻断其余）；**暂无**「退回
       全量 clone」兜底（可按需后续增强）。
    """
    if spec.sha:
        clone_args: list[str] = ["--filter=blob:none", "--no-checkout"]
    elif spec.subdir:
        clone_args = ["--filter=tree:0", "--sparse", "--depth", "1"]
        if spec.ref:
            clone_args += ["--branch", spec.ref]
    else:
        clone_args = ["--depth", "1"]
        if spec.ref:
            clone_args += ["--branch", spec.ref]

    await _git_clone_with_fallback(clone_args, spec.url, dest, timeout=timeout, env=env)

    if spec.sha:
        # blobless/no-checkout：按 sha 落实工作树（subdir 仅作 plugin 根路径，无需 sparse）。
        await _run_git(["-C", str(dest), "checkout", spec.sha], timeout=timeout, env=env)
    elif spec.subdir:
        await _run_git(["-C", str(dest), "sparse-checkout", "set", spec.subdir], timeout=timeout, env=env)

    return (dest / spec.subdir) if spec.subdir else dest


async def _git_head_sha(dest: Path, *, timeout: float, env: Mapping[str, str] | None) -> str | None:
    """``git rev-parse HEAD``（取 commitSha 物化记录用）；失败 → ``None`` / HEAD sha, ``None`` on failure。"""
    try:
        return (await _run_git(["-C", str(dest), "rev-parse", "HEAD"], timeout=timeout, env=env)).strip() or None
    except SkillStagingError as e:
        logger.warning("git rev-parse HEAD in %s failed (%s)", dest, e)
        return None


# ── plugin entry 解析 / plugin-entry parsing（marketplace.json/plugin.json/version 解析见 :mod:`skills.manifest`）──
def _entry_plugin_name(entry: Mapping[str, Any]) -> str:
    """
    plugin 条目 ID = entry.name（marketplace-v1 §4.1 必填，**严格 kebab**）/ The plugin entry name.

    安全（#272）：name 直接作外部 clone 的路径段（:func:`external_plugin_dir`），且落盘前会 ``rmtree``
    ——因此必须按 §4.1 严格校验，否则 ``"../../x"`` / 绝对路径可删除任意目录（与 rust `entry_plugin_name`
    同口径）。错误文案固定、**不回显** entry / name 原值（#263）。
    """
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise SkillStagingError("plugin entry missing required 'name'")
    if not is_valid_marketplace_name(name.strip()):
        raise SkillStagingError("plugin entry 'name' must be lowercase kebab-case (1-64 characters)")
    return name.strip()


def external_plugin_dir(home: Path, marketplace: str, plugin: str) -> Path:
    """
    独立 clone plugin 的落点 ``<home>/marketplace/.plugins/<mp>/<plugin>/`` / External plugin clone dir。

    归属边界（#258）：``url`` / ``github`` / ``cnb`` 的 ``installPath`` 即本根；``git-subdir`` 是它的后辈子目录
    （删除时删整个根）；**相对源不在本命名空间**——它们就地落在共享 catalog clone 内，卸载 / GC MUST NOT 删除。
    """
    return home / SOURCE_MARKETPLACE / _EXTERNAL_PLUGINS_NS / marketplace / plugin


def external_plugins_dir(home: Path, marketplace: str) -> Path:
    """
    某 marketplace 的**外树根** ``<home>/marketplace/.plugins/<mp>/``（#268 迁移重命名用）/ External-tree root。

    路径段格式的单一权威仍是 :func:`external_plugin_dir`；本函数只把它的 marketplace 级父目录暴露出来，
    迁移（F9：``.plugins/<old>`` → ``.plugins/<new>``）与候选派生共用，不复制字面量。
    """
    return external_plugin_dir(home, marketplace, "")


def _build_marketplace_ref(name: str, marketplace: str, frontmatter: dict[str, Any], version: str | None, skill_dir: Path) -> A2CSkillRef:
    """
    组装 marketplace 源 A2CSkillRef / Assemble a marketplace-source A2CSkillRef。

    ``source = "marketplace:<repo>"``（完整溯源，**不**进 name）；**无 ``uri``**（marketplace 源不带
    ``skill://``）；``path`` = SKILL 包根（就地 clone 树内，不复制）；``version`` 取自 entry/plugin.json/commitSha。
    """
    ref: A2CSkillRef = {
        "name": name,
        "source": f"{SOURCE_MARKETPLACE}:{marketplace}",
        "path": str(skill_dir.resolve()),
        "description": str(frontmatter["description"]),
    }
    _apply_frontmatter_optional_fields(ref, frontmatter)
    if version is not None:
        ref["version"] = str(version)
    return ref


def _scan_and_register_plugin_skills(
    marketplace: str,
    plugin_name: str,
    skill_dirs: list[Path],
    version: str | None,
    registry: SkillRegistry,
    seen: set[str],
) -> list[str]:
    """
    扫给定**容器目录**下 ``<skill>/SKILL.md`` 并注册 / Scan SKILL container dirs and register each SKILL。

    ``skill_dirs`` = 约定 ``<plugin 根>/skills`` + ``entry.skills`` / ``plugin.json.skills`` 覆写容器（§4.3，
    strict=true 追加合并；见 :func:`~a2c_smcp.computer.skills.manifest.resolve_skill_override_dirs`）。容器按
    resolve 后路径去重保序（约定径与覆写径同径只扫一次）。``name = <plugin>:<skill>``（``<plugin>`` = entry.name、
    ``<skill>`` = skill 目录 basename，frontmatter 仅作显示名、不改 ID，marketplace-v1 §2.1 防伪）。缺 frontmatter
    ``description`` / name 合成失败 / 本 run 重名（**跨容器**）→ 记 ERROR、跳过、不入册（失败降级，不抛）。每个容器
    仅扫**一级**（``iterdir``），不递归包内。
    """
    # 容器去重（resolve 后路径），保序——约定 skills/ 与覆写路径可能同径，仅扫一次。
    unique_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for d in skill_dirs:
        rp = d.resolve()
        if rp in seen_dirs:
            continue
        seen_dirs.add(rp)
        unique_dirs.append(d)

    existing = [d for d in unique_dirs if d.is_dir()]
    if not existing:
        logger.warning(
            "marketplace %r plugin %r has no SKILL container dir (convention %s/ + overrides all absent); no SKILLs registered",
            marketplace,
            plugin_name,
            SKILLS_SUBDIR,
        )
        return []

    registered: list[str] = []
    for skills_dir in existing:
        for skill_dir in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
            skill_md = skill_dir / SKILL_MD
            if not skill_md.is_file():
                continue
            try:
                frontmatter = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as e:  # #263：非 UTF-8 SKILL.md 同属「不可读」
                # #263：OSError 文本会带完整路径（本地相对 source 可内嵌凭据 URL）→ 路径 + 文本双脱敏。
                logger.error(
                    "marketplace %r plugin %r skill %r SKILL.md unreadable, skipped: %s",
                    redact_git_urls_in_text(marketplace),
                    redact_git_urls_in_text(plugin_name),
                    sanitize_segment_for_diagnostics(skill_dir.name),
                    safe_exception_text(e),
                )
                continue
            if not frontmatter.get("description"):
                logger.error(
                    "marketplace %r plugin %r skill %r missing frontmatter 'description', skipped",
                    redact_git_urls_in_text(marketplace),
                    redact_git_urls_in_text(plugin_name),
                    sanitize_segment_for_diagnostics(skill_dir.name),
                )
                continue
            try:
                name = synthesize_marketplace_name(plugin_name, skill_dir.name)
            except SkillNameError as e:
                logger.error(
                    "marketplace %r plugin %r skill name synthesis failed, skipped: %s (%s)",
                    redact_git_urls_in_text(marketplace),
                    redact_git_urls_in_text(plugin_name),
                    sanitize_segment_for_diagnostics(skill_dir.name),
                    sanitize_value_for_diagnostics(e.reason),
                )
                continue
            if name in seen:
                logger.error(
                    "duplicate marketplace SKILL name within staging run, keeping first: %s (%s)",
                    redact_git_urls_in_text(name),
                    sanitize_value_for_diagnostics(str(skill_dir)),
                )
                continue
            seen.add(name)
            ref = _build_marketplace_ref(name, marketplace, frontmatter, version, skill_dir)
            if registry.register_or_update(ref):
                registered.append(name)
    return registered


async def locate_plugin_root(
    marketplace: str,
    plugin_name: str,
    entry: Mapping[str, Any],
    catalog_dir: Path,
    plugin_root_base: str,
    home: Path,
    catalog_sha: str | None,
    *,
    refresh: bool = False,
    allow_clone: bool = True,
    timeout: float = DEFAULT_GIT_TIMEOUT,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, str | None]:
    """
    解析 plugin source 并 clone/定位其根，返回 ``(plugin_root, version_fallback_sha)`` / Resolve & clone/locate a plugin's root。

    plugin install（:mod:`a2c_smcp.computer.settings.installer`）与 :func:`_stage_one_plugin` 共用本原语，
    避免 plugin source 5 类解析（相对路径就地 / ``git-subdir`` sparse / ``url``·``github``·``cnb`` 独立 clone）
    重复实现。**不**扫描 / 注册 SKILL、**不**读 plugin.json——纯定位（install 需先拿 plugin 根再读
    ``mcp-servers/`` 做冲突预检，故定位须与 skill 扫描解耦）。

    - 相对路径（:class:`LocalPluginSource`）：就地在 catalog clone 内，越界保护（``is_within`` 词法判定）；
      ``version_fallback = catalog_sha``。
    - 独立 clone（:class:`GitCloneSpec`）：落 ``<home>/marketplace/.plugins/<mp>/<plugin>/``；复用条件——
      sha 锁版本既有 HEAD==pin 则复用、pin 变更则重 clone；非 sha 仅 ``refresh=False`` 复用。
      ``version_fallback = HEAD``。

    :param allow_clone: ``False`` 时**禁止任何 clone**（离线迁移 #268）：复用条件不满足 → 抛
        :class:`SkillStagingError`，**绝不**走 ``rmtree(dest) + git clone`` 破坏既有树。

    clone / source 解析失败 → :class:`SkillStagingError` / :class:`SkillSourceError`（上抛，调用方据失败降级）。
    """
    raw_source = entry.get("source")
    if raw_source is None:
        raise SkillSourceError(dict(entry), "plugin entry missing required 'source'")
    resolved = resolve_plugin_source(raw_source, plugin_root=plugin_root_base)
    # #263：错误回显一律用**归一化前**的原始 source —— `resolved.rel_path` 把 ``//`` 折叠成 ``/``，
    # URL 规则再也认不出 query / fragment（`./x=https://h/r.git?token=S#f` → `x=https:/h/r.git?token=S#f`）。
    source_display = redact_source_display(raw_source)

    if isinstance(resolved, LocalPluginSource):
        # 相对路径：就地在 catalog clone 内（不独立 clone）；越界保护（is_within 词法判定，两侧均已 resolve）。
        plugin_root = (catalog_dir / resolved.rel_path).resolve()
        if not is_within(plugin_root, catalog_dir.resolve()):
            raise SkillStagingError(f"relative plugin source escapes marketplace clone: {source_display!r}")
        version_fallback = catalog_sha
    else:  # GitCloneSpec：独立 clone（git-subdir sparse / sha 锁版本等）。
        ext_dir = external_plugin_dir(home, marketplace, plugin_name)
        # #272 纵深防御：名字已由 _entry_plugin_name 按 §4.1 严格 kebab 校验，但 clone 前会 rmtree(dest)
        # ——这里再断言落点确实在 skill home 内，避免任何上游绕过（直接调用本 API 的调用方）造成越界删除。
        # 两侧先 resolve：`..` 只在规范化后才体现为越界（词法前缀比较会把 `<home>/a/../../x` 误判为内部）。
        if not is_within(ext_dir.resolve(), home.resolve()):
            raise SkillStagingError("plugin install path escapes the skill home")
        head = await _git_head_sha(ext_dir, timeout=timeout, env=env) if ext_dir.exists() else None
        # 复用既有 clone 的条件（否则重 clone）：
        #  - sha 锁版本：既有 HEAD 已等于 pin → 复用（重 clone 无收益）；pin 变更（A→B）→ 重 clone 重 pin（守住
        #    refresh 契约，杜绝静默忽略新 sha）；
        #  - 非 sha：仅 refresh=False 复用；refresh=True 重 clone 拉最新。
        reuse = ext_dir.exists() and (head == resolved.sha if resolved.sha else not refresh)
        if not reuse:
            if not allow_clone:
                raise SkillStagingError(
                    "plugin root requires a clone, but cloning is disabled (offline migration); "
                    "run 'plugin install' / 'marketplace refresh' explicitly to fetch it"
                )
            await _git_clone_plugin(resolved, ext_dir, timeout=timeout, env=env)
            head = await _git_head_sha(ext_dir, timeout=timeout, env=env)
        plugin_root = (ext_dir / resolved.subdir) if resolved.subdir else ext_dir
        version_fallback = head

    if not plugin_root.is_dir():
        # #263：回显原始 source（已脱敏）而非解析后的路径——路径经归一化会丢掉 URL 语义，
        # query / fragment 与原值残留都会漏过 token 级脱敏。
        raise SkillStagingError(f"plugin root not found after resolve: {source_display}")
    return plugin_root, version_fallback


async def _stage_one_plugin(
    marketplace: str,
    plugin_name: str,
    entry: Mapping[str, Any],
    catalog_dir: Path,
    plugin_root_base: str,
    home: Path,
    registry: SkillRegistry,
    seen: set[str],
    catalog_sha: str | None,
    *,
    refresh: bool,
    timeout: float,
    env: Mapping[str, str] | None,
) -> list[str]:
    """解析 plugin source → 定位 plugin 根 → 扫描注册其 SKILL / Resolve source, locate root, scan & register。"""
    plugin_root, version_fallback = await locate_plugin_root(
        marketplace,
        plugin_name,
        entry,
        catalog_dir,
        plugin_root_base,
        home,
        catalog_sha,
        refresh=refresh,
        timeout=timeout,
        env=env,
    )
    plugin_manifest = read_plugin_metadata(plugin_root)
    # strict mode 冲突检测（§4.4）：strict=false + plugin.json 声明组件 → 抛 PluginManifestError，由外层
    # per-plugin 循环捕获降级（该 plugin 不入册、不阻断其余，符 #61 失败降级铁律）。
    check_strict_conflict(entry, plugin_manifest)
    version = resolve_plugin_version(entry, plugin_manifest, version_fallback)
    # 扫描容器 = 约定 skills/ + entry.skills / plugin.json.skills 覆写（§4.3，strict=true 追加合并；
    # 容器集合成单一权威见 :func:`~a2c_smcp.computer.skills.manifest.plugin_skill_container_dirs`，#271）。
    skill_dirs = plugin_skill_container_dirs(entry, plugin_manifest, plugin_root, strict=entry_is_strict(entry))
    return _scan_and_register_plugin_skills(marketplace, plugin_name, skill_dirs, version, registry, seen)


def _build_marketplace_record(
    prior: Mapping[str, Any] | None,
    source: Mapping[str, Any],
    clone_dir: Path,
    commit_sha: str | None,
    auto_update: bool,
    *,
    changed: bool,
    observed_manifest_name: str | None,
) -> MarketplaceRecord:
    """
    构造 ``known_marketplaces.json`` 单条记录 / Build one materialized marketplace record（§6.1）。

    - ``lastUpdated``：实际 clone/pull 或首次记录 → 刷新；纯复用 → 保留既有值（语义 = 最后**更新**时间）。
    - ``autoUpdate``：本次未传但既有记录为真 → **保留**（add 重复注册不得静默丢掉用户的自动更新旗）。
    - ``manifestNameBaseline``（#260）：既有值**永不改写**；无则取本次观测的清单名（``None`` = 本次未观测，
      例如纯复用路径 —— 保持 legacy 形态，留待下次实际 clone/refresh 补写）。
    """
    record: MarketplaceRecord = {
        "source": dict(source),  # type: ignore[typeddict-item]  # GitSource {type, url}
        "installLocation": str(clone_dir.resolve()),
    }
    prior_last = prior.get("lastUpdated") if prior else None
    record["lastUpdated"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if (changed or not prior_last) else prior_last
    if commit_sha:
        record["commitSha"] = commit_sha
    if auto_update or (prior is not None and bool(prior.get("autoUpdate"))):
        record["autoUpdate"] = True
    prior_baseline = prior.get(MANIFEST_NAME_BASELINE_FIELD) if prior else None
    # TypedDict 赋值须字面量键；读取侧仍用常量（`store.MarketplaceRecord` 已声明同名字段，二者不可漂移）。
    if isinstance(prior_baseline, str) and prior_baseline:
        record["manifestNameBaseline"] = prior_baseline
    elif observed_manifest_name:
        record["manifestNameBaseline"] = observed_manifest_name
    return record


def _record_known_marketplace(
    name: str,
    source: Mapping[str, Any],
    clone_dir: Path,
    commit_sha: str | None,
    auto_update: bool,
    home: Path,
    env: Mapping[str, str] | None,
    *,
    changed: bool,
    observed_manifest_name: str | None = None,
    guard_identity: bool = False,
) -> bool:
    """
    写 ``known_marketplaces.json`` 物化记录（持锁原子 RMW）/ Record into known_marketplaces.json（§6.1）。

    **纯复用路径**的写入口（``stage_marketplace_skills`` 在 clone 已在、非 refresh 时调用）；真正的注册提交
    走 :func:`commit_marketplace_registration`。两者共用 :func:`_build_marketplace_record`；当既有记录与待写
    值等价时**不改记录内容**（``update_known_marketplaces`` 仍会重写同一份 JSON——本层无「跳过写」语义）。

    :return: ``False`` = 身份判据拒写（调用方 MUST 跳过注册——否则 registry 会出现 ``list/info`` 里不存在的
        marketplace，reconcile / remove 均无法清理）；**拒写 ∧ 落盘失败同为 ``False``**（不得翻回可注册）。
        ``True`` = 已写 / 无需写 / 无拒写前提下的写失败（降级继续）。
    :param guard_identity: **复用路径必开**（#260 独立审查 🟡2）。复用分支没有经过提交点，若直接写账本可造出
        两种坏态：①把既有记录的 ``source`` 静默改成新值，而盘上 clone 仍是旧库；②为同一 source 新建**第二个**
        名字的注册。故写前做无 swap 的最小判据——既有记录 source 不同 → 拒写；无既有记录但同源已挂在别的
        名字下 → 拒写；无既有记录且清单不可读（无法证明身份）→ 拒写。只记 ERROR，不抛（降级铁律）。

    失败（锁不可得 / I/O）仅记 ERROR、**不**中断 staging（物化记录是诊断/对账元数据，丢失靠下次 reconcile 重建）。

    settings.store 经 skills.home 反向依赖本包，故在此**惰性 import** 破除模块级环依赖（store 仅在本函数调用时
    才被加载，彼时所有模块已初始化完毕）。
    """
    from a2c_smcp.computer.settings.store import update_known_marketplaces

    outcome: dict[str, bool] = {"rejected": False}

    def _mutate(current: KnownMarketplacesFile) -> None:
        marketplaces = current["marketplaces"]
        prior = marketplaces.get(name)
        if guard_identity:
            if prior is not None:
                if not same_source(prior.get("source"), source):
                    logger.error(
                        "marketplace %r reuse: recorded source differs from the requested one; record left untouched",
                        redact_ledger_key(name),
                    )
                    outcome["rejected"] = True
                    return None
            else:
                other = registered_name_for_source(marketplaces, source)
                if other is not None:
                    logger.error(
                        "marketplace %r reuse: this source is already registered as %r; not creating a second record",
                        redact_ledger_key(name),
                        redact_ledger_key(other),
                    )
                    outcome["rejected"] = True
                    return None
                if not observed_manifest_name:
                    logger.error(
                        "marketplace %r reuse: manifest unreadable, refusing to create a registration record",
                        redact_ledger_key(name),
                    )
                    outcome["rejected"] = True
                    return None
        record = _build_marketplace_record(
            prior,
            source,
            clone_dir,
            commit_sha,
            auto_update,
            changed=changed,
            observed_manifest_name=observed_manifest_name,
        )
        if prior is not None and dict(prior) == record:
            # 记录已等价：不改内存结构（`update_known_marketplaces` 仍会重写同一份 JSON——本层无「跳过写」
            # 语义）。这里的作用是**不改变记录内容**，不是阻止落盘。
            return None
        marketplaces[name] = record
        return None

    try:
        update_known_marketplaces(_mutate, home, env)
    except Exception as e:  # 锁不可得 / I/O 失败 → 不阻断 staging
        logger.error("failed to record known_marketplaces.json for %r: %s", redact_ledger_key(name), e)
        # 身份判据已在 mutator 里拒写时，落盘失败**不能**翻回 True——否则调用方继续注册 SKILL，
        # 复活「registry 有、账本无/异源」的分叉（#260 终审 🟡1）。
        return not outcome["rejected"]
    return not outcome["rejected"]


# ── 注册身份校验与提交点（#260）/ Registration identity checks & commit point ──
def registration_violation(
    name: str,
    source: Mapping[str, Any],
    prior: Mapping[str, Any] | None,
    known: Mapping[str, Any],
    observed_manifest_name: str,
    *,
    env: Mapping[str, str] | None,
    cwd: Path | None = None,
    flag_settings_path: Path | None = None,
    policy_settings: Mapping[str, Any] | None = None,
) -> MarketplaceIdentityError | None:
    """
    注册提交点的身份判定（**唯一**权威）/ The single identity predicate of the registration commit point.

    读取 ``known``（锁内刚读到的账本 ``marketplaces`` 快照）与 merged settings 引用，返回违约对象（无违约 → ``None``）。
    引用视图的原始轴（``env`` / ``cwd`` / ``flag_settings_path`` / ``policy_settings``，#296）由调用方注入并原样
    透传给 :func:`~a2c_smcp.computer.skills.marketplace_identity.intent_reference_pids`；``policy_settings=None``
    由下游按 ``env`` 现解析 ambient policy（显式 ``{}`` = 无 policy），其余轴 ``None`` = 该层既有回退：

    | 场景 | 判定 |
    |---|---|
    | 新注册 ∧ 同 source 已以他名注册 | :data:`REASON_SOURCE_CONFLICT`（诊断给旧名与处置） |
    | 新注册 ∧ 存在 ``<plugin>@<name>`` 意图引用 | :data:`REASON_DANGLING_REFERENCES`（§5.14 remove/re-add） |
    | 新注册 ∧ 观测清单名 ≠ 注册名 | :data:`REASON_EXPECTED_NAME_MISMATCH`（D1：不以非清单名注册） |
    | 已注册 ∧ source 不同 | :data:`REASON_NAME_CONFLICT`（同名不同源 MUST 拒绝，防并发静默换源） |
    | 已注册 ∧ 有 baseline ∧ 观测 ≠ baseline | :class:`MarketplaceNameChangeError`（§5.14 refresh 改名） |
    | 已注册 ∧ 无 baseline（legacy） | 不违约 —— 首次观测即建立 baseline、保留旧注册名 |

    **调用方须持账本锁**（由 :func:`commit_marketplace_registration` 保证）。
    """
    if prior is None:
        existing_name = registered_name_for_source(known, source)
        if existing_name is not None and existing_name != name:
            # 账本键可被手编成携带 URL 凭据的串（#261 同口径）→ 回显前统一脱敏（URL 形态走诊断面权威，
            # 散文脱敏只去 userinfo、**保留 path**，挡不住路径段凭据）。
            shown_existing = redact_ledger_key(existing_name)
            return MarketplaceIdentityError(
                f"this source is already registered as {shown_existing!r}; registering it again as {name!r} is "
                f"refused (a marketplace name MUST bind at most one source, runtime-contract §5.14). Remove the "
                f"old registration first ('marketplace remove {shown_existing}'), or use the existing name; "
                f"in-place rename is handled by the #268 migration.",
                reason=REASON_SOURCE_CONFLICT,
                details={
                    "existingName": shown_existing,
                    "name": name,
                    "remedy": f"marketplace remove {shown_existing}",
                },
            )
        references = intent_reference_pids(
            name,
            env=env,
            cwd=cwd,
            flag_settings_path=flag_settings_path,
            policy_settings=policy_settings,
        )
        if references:
            shown_refs = references[:5]
            suffix = "…" if len(references) > len(shown_refs) else ""
            return MarketplaceIdentityError(
                f"cannot register marketplace {name!r}: plugin intent references still point at that name "
                f"({', '.join(shown_refs)}{suffix}). The previous registration is gone, so the source cannot be "
                f"proven unchanged — re-adding here could silently rebind those references; remove them first.",
                reason=REASON_DANGLING_REFERENCES,
                details={"name": name, "references": shown_refs, "referenceCount": len(references)},
            )
        if observed_manifest_name != name:
            return MarketplaceIdentityError(
                f"marketplace manifest declares name {observed_manifest_name!r}, but the registration name is "
                f"{name!r}; a marketplace is registered under its manifest name (pass --name {observed_manifest_name} "
                f"to check, or update the caller).",
                reason=REASON_EXPECTED_NAME_MISMATCH,
                details={"manifestName": observed_manifest_name, "expectedName": name},
            )
        return None

    if not same_source(prior.get("source"), source):
        prior_source = prior.get("source")
        return MarketplaceIdentityError(
            f"marketplace name {name!r} is already registered from a different source "
            f"({display_source(prior_source)}); refusing to replace it. Remove the old registration first "
            f"('marketplace remove {name}') and add the new source explicitly.",
            reason=REASON_NAME_CONFLICT,
            details={
                "name": name,
                "existingSource": display_source(prior_source),
                "remedy": f"marketplace remove {name}",
            },
        )
    baseline = prior.get(MANIFEST_NAME_BASELINE_FIELD)
    if not isinstance(baseline, str) or not baseline:
        return None  # legacy：首次观测建立 baseline（保留旧注册名，不报改名）
    if observed_manifest_name != baseline:
        return MarketplaceNameChangeError(
            f"marketplace {name!r} was refreshed from a manifest that renames it to {observed_manifest_name!r}; "
            f"the refresh is refused and the existing registration/content is kept unchanged (a marketplace name "
            f"MUST NOT be silently renamed, runtime-contract §5.14). Rename it explicitly"
            f"{_rename_hint(name, observed_manifest_name)}.",
            details={
                "name": redact_ledger_key(name),
                "manifestName": observed_manifest_name,
                # baseline 来自账本（可被手编成携带凭据的串）→ 回显前脱敏；比较仍用原值。
                "baselineManifestName": redact_ledger_key(baseline),
            },
        )
    return None


def _rename_hint(name: str, observed_manifest_name: str) -> str:
    """改名拒绝的可执行处置提示（不含内部实现细节）/ Executable remedy hint for a rename rejection."""
    return (
        f" (e.g. 'marketplace remove {name}' then 'marketplace add <url>') or migrate the registration "
        f"with the #268 migration tooling"
    )


@dataclass(frozen=True, slots=True)
class MarketplaceCommit:
    """一次注册提交的结果 / Outcome of one registration commit."""

    committed: bool
    trash: Path | None = None
    idempotent: bool = False


def commit_marketplace_registration(
    name: str,
    source: Mapping[str, Any],
    *,
    pending_clone: Path,
    clone_dir: Path,
    observed_manifest_name: str,
    commit_sha: str | None,
    auto_update: bool,
    home: Path,
    env: Mapping[str, str] | None,
    strict: bool,
    allow_replace: bool,
    cwd: Path | None = None,
    flag_settings_path: Path | None = None,
    policy_settings: Mapping[str, Any] | None = None,
) -> MarketplaceCommit:
    """
    **唯一**的注册提交点：锁内身份复核 → 原子换入 clone → 写账本 / The single, locked registration commit.

    一次 ``update_known_marketplaces``（旁车锁覆盖 load→mutate→save）内完成三件事，杜绝「判定用旧快照、写入
    用新快照」的窗口：

    1. :func:`registration_violation` 复核（同名不同源 / 同源不同名 / 断链引用 / 清单名不符 / 改名）；
    2. ``clone_dir → .trash-*``、``pending_clone → clone_dir``（同 fs 两次 rename，锁内只做 O(1) 操作）；
    3. 写记录（含 ``manifestNameBaseline``）。

    **异常策略**：``strict=True``（add 路径）→ 身份违约抛 :class:`MarketplaceIdentityError`；``strict=False``
    （reconcile / recovery / refresh / rebuild）→ 记 ERROR、**不换不写**、返回 ``committed=False`` 降级。
    **唯一例外**：清单改名（:class:`MarketplaceNameChangeError`）任何路径都抛——§5.14 要求 refresh 结果
    可判别，不得报成功/no-op。

    ``allow_replace=False``（add）时：同名同源且 clone 已在 → **幂等**（丢弃 pending、不换不写、返回
    ``idempotent=True``）；同名同源但 clone 缺失 → 照常换入（修复路径）。``allow_replace=True``（refresh /
    缺失重建）→ 总是换入。

    引用判定使用调用方注入的 settings 原始轴（``cwd`` / ``flag_settings_path`` / ``policy_settings``，#296）；
    ``policy_settings=None`` 由 :func:`registration_violation` 下游按 ``env`` 现解析 ambient policy
    （与 rust#300 同口径；显式 ``{}`` = 无 policy），其余轴 ``None`` = 该层既有回退。尚未接线的复用路径
    （reconcile / recovery / installer）因此**仍会**读到机器 policy，不会再漏掉该层引用。

    .. note::
       引用解析在账本锁内进行（既有设计：判定与写入须同一快照）。settings 文件读取不取账本锁、无死锁；
       flag / policy 层接入会略延长临界区，把解析迁出锁外属后续跟进（对齐 rust 的锁外解析）。

    :return: :class:`MarketplaceCommit`；``trash`` 非空时调用方须**在锁外**删除（锁内 rmtree 会阻塞事件循环
        并放大锁竞争）。
    :raises MarketplaceIdentityError: ``strict`` 下的身份违约；:class:`MarketplaceNameChangeError`（任何路径）。
    """
    from a2c_smcp.computer.settings.store import update_known_marketplaces

    # ``committed`` = 注册事实成立（含幂等 no-op）；``swapped`` = 本次真的动过目录（rename 已发生）。
    # 回滚**只看 ``swapped``**：幂等分支没有换入，若按 committed 回滚会把正在使用的既有 clone 删掉。
    outcome: dict[str, Any] = {"committed": False, "swapped": False, "trash": None, "idempotent": False}

    def _mutate(current: KnownMarketplacesFile) -> None:
        marketplaces = current["marketplaces"]
        prior = marketplaces.get(name)
        if prior is not None and not allow_replace and clone_dir.exists() and same_source(prior.get("source"), source):
            # 同名同源重复 add / reconcile：幂等——丢弃 pending、不换不写（不刷新 lastUpdated/commitSha）。
            outcome.update(committed=True, idempotent=True)
            return None
        violation = registration_violation(
            name,
            source,
            prior,
            marketplaces,
            observed_manifest_name,
            env=env,
            cwd=cwd,
            flag_settings_path=flag_settings_path,
            policy_settings=policy_settings,
        )
        if violation is not None:
            if strict or isinstance(violation, MarketplaceNameChangeError):
                raise violation
            logger.error(
                "marketplace %r registration rejected (%s); keeping the existing registration untouched",
                redact_git_urls_in_text(name),
                violation.reason,
            )
            outcome.update(committed=False, reason=violation.reason)
            return None
        record = _build_marketplace_record(
            prior,
            source,
            clone_dir,
            commit_sha,
            auto_update,
            changed=True,
            observed_manifest_name=observed_manifest_name,
        )
        trash: Path | None = None
        if clone_dir.exists():
            trash = clone_dir.with_name(f"{_MARKETPLACE_TRASH_PREFIX}{name}-{os.getpid()}-{uuid.uuid4().hex[:8]}")
            os.replace(clone_dir, trash)
        try:
            os.replace(pending_clone, clone_dir)
        except OSError:
            if trash is not None:
                os.replace(trash, clone_dir)  # 换入失败 → 恢复旧树，再让异常冒泡
            raise
        marketplaces[name] = record
        outcome.update(committed=True, swapped=True, trash=trash)
        return None

    try:
        update_known_marketplaces(_mutate, home, env)
    except BaseException:
        if outcome.get("swapped"):
            # 账本写失败（原子写不产生半截文件）→ 尽力回滚目录：删掉刚换入的新树；旧树（若有）从 trash 复位。
            trash = outcome.get("trash")
            shutil.rmtree(clone_dir, ignore_errors=True)
            if isinstance(trash, Path) and trash.exists():
                try:
                    os.replace(trash, clone_dir)
                except OSError:  # 回滚 best-effort：失败不掩盖原异常
                    logger.error(
                        "failed to restore the previous clone of %r after a commit failure", redact_git_urls_in_text(name)
                    )
        raise
    return MarketplaceCommit(
        committed=bool(outcome.get("committed")),
        trash=outcome.get("trash"),
        idempotent=bool(outcome.get("idempotent")),
    )


async def add_marketplace_source(
    source: Mapping[str, Any],
    home: Path,
    *,
    expected_name: str | None = None,
    auto_update: bool = False,
    timeout: float = DEFAULT_GIT_TIMEOUT,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    flag_settings_path: Path | None = None,
    policy_settings: Mapping[str, Any] | None = None,
) -> str:
    """
    ``marketplace add`` 的注册事务：staging clone → 读清单名 → 严格提交 / Register one marketplace from a source.

    **不做** SKILL 扫描——调用方在返回最终注册名后调 :func:`stage_marketplace_skills`（clone 已就位 → 复用
    路径）完成物化。失败（清单非法 / ``--name`` 不符 / 冲突）抛 :class:`MarketplaceIdentityError`，且
    staging 目录在 ``finally`` 清理（零残留）。

    :param expected_name: ``--name``（D6 B：**期望清单名**，不是别名）；不符即 ``expected-name-mismatch``。
    :param cwd: 引用守卫的 project/local 锚点（#296）；``None`` = 进程 cwd。
    :param flag_settings_path: 引用守卫的 flag 层文件（#296）；``None`` = 无 flag 层。
    :param policy_settings: 引用守卫的 policy 层视图（#296）；``None`` = 按 ``env`` 现解析，``{}`` = 无 policy。
    :return: 最终注册名（= 清单顶层 ``name``）。
    """
    if expected_name is not None and not is_valid_marketplace_name(expected_name):
        # 公开 API 纵深防御（#260 独立审查 🟡5）：`expected_name` 直接参与 staging/落点路径段，`../../x`
        # 会把 staging 目录与清扫面带出 home。CLI 入口已校验，此处兜住库层直接调用方。
        raise MarketplaceIdentityError(
            f"--name {expected_name!r} is not a valid marketplace name (strict kebab-case, 1-64)",
            reason=REASON_INVALID_NAME,
        )

    clone_dir = marketplace_skill_dir(home, expected_name or "placeholder")
    purge_stale_marketplace_temps(clone_dir)
    url = marketplace_clone_url(source)
    pending = await clone_marketplace_to_staging(url, clone_dir, timeout=timeout, env=env)
    try:
        observed = read_manifest_marketplace_name(pending)  # 非法/缺失 → validation（不落地）
        if expected_name is not None and expected_name != observed:
            raise MarketplaceIdentityError(
                f"marketplace manifest declares name {observed!r}, but --name {expected_name!r} was requested; "
                f"--name only asserts the expected manifest name and never renames a marketplace.",
                reason=REASON_EXPECTED_NAME_MISMATCH,
                details={"manifestName": observed, "expectedName": expected_name},
            )
        target = marketplace_skill_dir(home, observed)
        commit_sha = await _git_head_sha(pending, timeout=timeout, env=env)
        outcome = commit_marketplace_registration(
            observed,
            source,
            pending_clone=pending,
            clone_dir=target,
            observed_manifest_name=observed,
            commit_sha=commit_sha,
            auto_update=auto_update,
            home=home,
            env=env,
            strict=True,
            allow_replace=False,
            cwd=cwd,
            flag_settings_path=flag_settings_path,
            policy_settings=policy_settings,
        )
        if outcome.trash is not None:
            shutil.rmtree(outcome.trash, ignore_errors=True)  # 锁外删旧树
        return observed
    finally:
        # 提交成功时 pending 已被 rename 走；幂等 / 失败 / 拒绝时它仍在 → 清掉（零残留）。
        shutil.rmtree(pending, ignore_errors=True)


async def stage_marketplace_skills(
    name: str,
    source: Mapping[str, Any],
    registry: SkillRegistry,
    home: Path,
    *,
    plugin_filter: set[str] | None = None,
    auto_update: bool = False,
    refresh: bool = False,
    timeout: float = DEFAULT_GIT_TIMEOUT,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    flag_settings_path: Path | None = None,
    policy_settings: Mapping[str, Any] | None = None,
) -> list[str]:
    """
    clone/refresh **单个** marketplace 并物化其 plugin SKILL → 注册进 Registry / Stage one marketplace's SKILLs。

    对账编排（declared∖materialized additive-only diff）、``enabledPlugins`` 过滤、孤儿清理归 reconciler（#62）；
    本函数只「clone 一个 marketplace + 解析 plugin source + 扫描 skills + 注册」。失败降级铁律（design §2.2 /
    工单 §8）：clone/pull/解析/物化失败 → 记 ERROR、该源 / 该 plugin 不入 Registry、**不**抛、**不**阻断其余。

    :param name: marketplace 名（``known_marketplaces.json`` key + ``<home>/marketplace/<name>/`` clone 目录段）。
    :param source: marketplace git 源 ``{type:"git", url}``（:class:`~a2c_smcp.computer.settings.schema.GitSource`）。
    :param registry: 目标 :class:`SkillRegistry`。
    :param home: SKILL Home 绝对根。
    :param plugin_filter: 仅物化这些 plugin 名（``None`` = marketplace.json 全部）；#62 注入 ``enabledPlugins ∩ installed``。
    :param auto_update: 写入物化记录的 ``autoUpdate`` 旗（仅记录，本函数不据此自动刷新）。
    :param refresh: ``True`` → 重新 clone 到 staging（**不再原地 ``git pull``**）并通过提交点原子换入；独立
        plugin 亦重 clone（sha 锁版本例外：仅在既有 HEAD ≠ pin 时重 clone，等于 pin 则复用）；``False`` →
        缺失才 clone、已存在则就地复用（重扫）。
    :param cwd: 引用守卫的 project/local 锚点（#296），仅作用于 clone / refresh 的提交点；纯复用路径不读引用。
    :param flag_settings_path: 引用守卫的 flag 层文件（#296），同上。
    :param policy_settings: 引用守卫的 policy 层视图（#296），同上；``None`` = 按 ``env`` 现解析，``{}`` = 无 policy。

    :raises MarketplaceNameChangeError: **唯一**新增抛点——本次实际 clone/refresh 观测到的清单名与账本
        ``manifestNameBaseline`` 不符（§5.14 改名拒绝）。调用方 MUST 捕获并**区分于普通失败**（refresh 报
        ``validation`` 而非 updated/unchanged；reconcile 归 ``report.validation``（§5.14 不进入 degraded）；
        recovery / rebuild 降级）。其余失败
        （clone/pull/清单不可读/身份违约的非 add 路径）维持既有「记 ERROR 不抛」降级铁律。

    .. note::
       本函数经 :func:`_record_known_marketplace` 写 ``known_marketplaces.json`` 时持**同步阻塞**文件锁
       （:func:`~a2c_smcp.computer.settings.store.file_lock`，竞争时 ``time.sleep`` 退避）。当前单 marketplace
       串行调用无碍；若编排方（#62）以 ``asyncio.gather`` 并发 stage 多个 marketplace，须串行化或用
       ``loop.run_in_executor`` 包裹，避免阻塞事件循环（store.py 同步设计的固有约束）。
    :param timeout: 单次 git 操作超时（秒）。
    :param env: git 子进程环境（默认 ``os.environ``；便于测试注入）。
    :return: 本次成功注册 / 刷新的 SKILL name 列表（供 reconciler / watcher diff 孤儿）。
    """
    registered: list[str] = []

    # name 直接作 <home>/marketplace/<name>/ 路径段——本函数已进公开 API（__all__），加防御纵深：
    # 仅接受严格 kebab marketplace 名（与 settings load 的 is_valid_marketplace_name 同契约），天然拒
    # ``..`` / ``/`` 等路径穿越向量（上游 settings 已校验，此处兜底未来非 settings 调用方）。
    if not is_valid_marketplace_name(name):
        # #261：账本键可能被手编成携带 URL 凭据的串（rust `test_invalid_marketplace_name_log_redacts_embedded_credentials`）。
        logger.error(
            "marketplace name %r is invalid (must be strict-kebab, 1-64), skipped (not registered)",
            redact_ledger_key(name),
        )
        return registered

    try:
        url = marketplace_clone_url(source)
    except SkillSourceError:
        # #261：SkillSourceError 消息内嵌 source dict 原值（可能是 URL 凭据，也可能是 `glpat-...`
        # 这类非 URL secret）；不插值全文，只记脱敏后的 marketplace 名（对齐 rust：非法 source 只记 name）。
        logger.error(
            "marketplace %r has invalid source, skipped (not registered)",
            redact_ledger_key(name),
        )
        return registered

    # home 由调用方保证存在（与 stage_mcp_skills / stage_user_skills 一致）；clone 目录父级由
    # _git_clone_with_fallback / 提交点落盘前 mkdir。
    clone_dir = marketplace_skill_dir(home, name)

    # #260：需要「新内容」时（缺失 or refresh）一律先 clone 到 staging，身份校验与原子换入都在锁内提交点完成
    # ——刷新被拒（清单改名）时旧 clone / 旧账本 / 旧能力零损伤；refresh 不再原地 git pull。
    pending: Path | None = None
    if refresh or not clone_dir.exists():
        purge_stale_marketplace_temps(clone_dir)
        try:
            pending = await clone_marketplace_to_staging(url, clone_dir, timeout=timeout, env=env)
        except SkillStagingError as e:
            logger.error(
                "marketplace %r clone/refresh failed, keeping the existing clone (if any): %s",
                redact_git_urls_in_text(name),
                safe_exception_text(e),
            )
            return registered

    commit_sha: str | None = None
    if pending is not None:
        try:
            observed = read_manifest_marketplace_name(pending)
        except MarketplaceIdentityError as e:
            # 清单不可读 → 无法判定身份：不换内容、不写账本（旧注册保持原样），按既有降级记 ERROR。
            shutil.rmtree(pending, ignore_errors=True)
            logger.error(
                "marketplace %r manifest unusable, registration not updated: %s",
                redact_git_urls_in_text(name),
                e,
            )
            return registered
        from a2c_smcp.computer.settings.store import SettingsLockError

        try:
            commit_sha = await _git_head_sha(pending, timeout=timeout, env=env)
            try:
                outcome = commit_marketplace_registration(
                    name,
                    source,
                    pending_clone=pending,
                    clone_dir=clone_dir,
                    observed_manifest_name=observed,
                    commit_sha=commit_sha,
                    auto_update=auto_update,
                    home=home,
                    env=env,
                    strict=False,
                    allow_replace=True,
                    cwd=cwd,
                    flag_settings_path=flag_settings_path,
                    policy_settings=policy_settings,
                )
            except (SettingsLockError, OSError) as e:
                # 账本锁被占满 / 写盘失败：按既有降级铁律记 ERROR 返回空（本函数只放行改名拒绝这一个抛点），
                # 否则 `refresh all` / reconcile / recovery 的裸循环会被整段打断。
                logger.error(
                    "marketplace %r registration commit failed, keeping the existing clone (if any): %s",
                    redact_git_urls_in_text(name),
                    safe_exception_text(e),
                )
                return registered
        finally:
            shutil.rmtree(pending, ignore_errors=True)  # 成功时已被 rename 走；失败/拒绝时清 staging
        if not outcome.committed:
            return registered  # 降级：账本与内容均未变（旧注册继续可用）
        if outcome.trash is not None:
            shutil.rmtree(outcome.trash, ignore_errors=True)  # 旧树在**锁外**删（锁内只做 rename）
    else:
        # 纯复用（离线优先）：不触网；本地清单可读时取之作为 baseline 依据，并开身份守卫（不写与盘上 clone
        # 不符的 source、不为同源新建第二个注册）。
        commit_sha = await _git_head_sha(clone_dir, timeout=timeout, env=env)
        try:
            local_manifest_name: str | None = read_manifest_marketplace_name(clone_dir)
        except MarketplaceIdentityError:
            local_manifest_name = None
        recorded = _record_known_marketplace(
            name,
            source,
            clone_dir,
            commit_sha,
            auto_update,
            home,
            env,
            changed=False,
            observed_manifest_name=local_manifest_name,
            guard_identity=True,
        )
        if not recorded:
            # 身份判据拒写 → 不注册该 clone 的 SKILL：否则 registry 出现账本里不存在的 marketplace，
            # `marketplace list/info` 看不到、reconcile / remove 也清不掉（#260 终审 🟡3）。
            logger.error("marketplace %r registration refused, skipping skill registration", redact_ledger_key(name))
            return registered

    try:
        manifest = read_marketplace_manifest(clone_dir)
    except PluginManifestError as e:
        logger.error(
            "marketplace %r manifest invalid, skipped (clone kept): %s",
            redact_git_urls_in_text(name),
            safe_exception_text(e),
        )
        return registered

    plugins = manifest.get("plugins")
    if not isinstance(plugins, list):
        logger.error("marketplace %r manifest 'plugins' is not an array, skipped: %s", name, type(plugins).__name__)
        return registered

    plugin_root_base = resolve_plugin_root_base(manifest)
    seen: set[str] = set()
    for entry in plugins:
        if not isinstance(entry, Mapping):
            # #263：只记类型名（与 validator 同口径）——整值回显对裸 token（非 URL 形态）无脱敏能力。
            logger.error(
                "marketplace %r has a non-object plugin entry (got %s), skipped",
                redact_git_urls_in_text(name),
                type(entry).__name__,
            )
            continue
        try:
            plugin_name = _entry_plugin_name(entry)
        except SkillStagingError as e:
            logger.error(
                "marketplace %r plugin entry invalid, skipped: %s",
                redact_git_urls_in_text(name),
                safe_exception_text(e),
            )
            continue
        if plugin_filter is not None and plugin_name not in plugin_filter:
            continue
        try:
            names = await _stage_one_plugin(
                name,
                plugin_name,
                entry,
                clone_dir,
                plugin_root_base,
                home,
                registry,
                seen,
                commit_sha,
                refresh=refresh,
                timeout=timeout,
                env=env,
            )
            registered.extend(names)
        except (SkillSourceError, SkillStagingError, PluginManifestError) as e:
            # PluginManifestError 含 strict=false 冲突（§4.4）——预期降级，记 ERROR、该 plugin 不入册、不阻断其余。
            # 注：#272 起 plugin_name 必经 `_entry_plugin_name` 严格 kebab 校验，内嵌凭据结构上不可达；
            # 此处脱敏与 `e` 的文本脱敏保留为纵深防御（新增携带 entry/source 的 raise 点时不至于开洞）。
            logger.error(
                "marketplace %r plugin %r staging failed, skipped: %s",
                redact_git_urls_in_text(name),
                redact_git_urls_in_text(plugin_name),
                safe_exception_text(e),
            )
        except Exception as e:  # 失败降级铁律：单 plugin 任意异常不阻断其余
            # #263：`exc_info=True` 的 traceback 由 logging 直接渲染、无法脱敏 ⇒ 先格式化再整体脱敏后单条输出。
            logger.error(
                "marketplace %r plugin %r unexpected staging error, skipped: %s\n%s",
                redact_git_urls_in_text(name),
                redact_git_urls_in_text(plugin_name),
                safe_exception_text(e),
                sanitize_text_for_diagnostics(
                    redact_git_urls_in_text("".join(traceback.format_exception(type(e), e, e.__traceback__)))
                ),
            )
    return registered
