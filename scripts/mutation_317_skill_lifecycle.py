#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
#317/#323 SKILL 生命周期（stdio EOF tap / list_changed 刷新 / 原子物化 / 回滚 fail-closed）的**可复现变异矩阵**
（dev-only，不进 CI）。

背景：验收要求「绕过 stdio EOF tap / 回退陈旧缓存类全局集合代理 / 物化直写 final / 回滚失败不 unregister」
各轴都必须让定向用例转红。本脚本把每个不变量逐个注入为 mutation，运行对应定向用例，断言必须转红
（KILLED）。全部 mutation 在 ``try/finally`` 内应用与还原，任何中断都会把源文件恢复原样；结束前逐字节
校验还原成功。

与 #317 A 审查三变异的对应关系：M2 是「回退陈旧缓存」在 #323 代码形态下的**等效重定锚**——两者都是
「用某个全局 URI 集合代理成功完成的全量列表」；#323 起该路径不做集合比较，故改为重引 source-blind
union 短路，由共享 URI 用例击杀。M4 为 #323 自身的 fail-closed 守护。

运行（在项目 venv 内；脚本会临时改写源码，勿与编辑/并发 run 同时进行）::

    uv run --no-sync python scripts/mutation_317_skill_lifecycle.py            # 应用变异并跑定向用例
    uv run --no-sync python scripts/mutation_317_skill_lifecycle.py --check    # 只读：校验各 old 片段仍唯一定位

进入变异循环前先跑 :func:`baseline`（每条变异的目标用例子集必须各自全绿，否则「失败」证明不了是变异造成的）；
子进程带硬超时（挂起不是 KILLED，且 ``finally`` 必须能还原）。备份目录按 PID 隔离（``mut323_<pid>_*``），
结束逐文件 sha256 校验还原。

退出码：全部 KILLED → 0；任一 SURVIVED / SETUP-FAIL → 1。
"""

from __future__ import annotations

import hashlib
import os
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

COMPUTER = "a2c_smcp/computer/computer.py"
STAGING = "a2c_smcp/computer/skills/staging.py"
STDIO = "a2c_smcp/computer/mcp_clients/stdio_client.py"

T_STDIO = "tests/unit_tests/computer/mcp_clients/test_stdio_client.py"
T_HANDLER = "tests/unit_tests/computer/test_skill_lifecycle_discovery.py"
T_STAGING = "tests/unit_tests/computer/skills/test_staging.py"
T_WIRE = "tests/integration_tests/computer/test_shared_skill_list_changed_wire.py"

_EOF_WRAP = (
    "        read_stream = cast(\n"
    '            "MemoryObjectReceiveStream[SessionMessage | Exception]",\n'
    "            _EOFWatchReceiveStream(stdout, self._on_transport_eof),\n"
    "        )\n"
)

_HANDLER_HEAD = "        revision_before = self._skill_registry.revision\n"
_HANDLER_TAIL = (
    "        except Exception as e:\n"
    '            logger.error(f"SKILL 重物化失败: {e}", exc_info=True)\n'
    "            # 异常轮可能已产生**部分** registry 变更（staging 中途异常）→ 补发通知，与后台 loop 同口径。\n"
    "            if self._skill_registry.revision != revision_before and not self._skill_refresh_stopped:\n"
    "                self._skill_debouncer.mark_dirty()\n"
)

_HANDLER_BODY = _HANDLER_HEAD + "        try:\n            await self._restage_mcp_skills()\n" + _HANDLER_TAIL

_UNION_SHORTCUT = (
    _HANDLER_HEAD
    + "        try:\n"
    "            if self.mcp_manager is not None:\n"
    "                _pairs = await self.mcp_manager.list_skill_resources()\n"
    "                _listed = {str(_res.uri) for _srv, _res in _pairs}\n"
    "                _active = {\n"
    '                    str(_ref.get("uri", ""))\n'
    "                    for _ref in self._skill_registry.active_refs()\n"
    '                    if str(_ref.get("source", "") or "").startswith("mcp:")\n'
    "                }\n"
    "                if _listed == _active:\n"
    "                    return\n"
    "            await self._restage_mcp_skills()\n" + _HANDLER_TAIL
)

_STAGING_WORK = '            work = mcp_skill_dir(home, bid, f".staging-{uuid.uuid4().hex}-{leaf}")\n'
_STAGING_WORK_DIRECT = "            work = mcp_skill_dir(home, bid, leaf)\n"

_LOST_OLD_VERSION_LOG = (
    '                "atomic swap failed and previous package is gone for %s; dropping registered skill %s (%s)",\n'
    "                sanitize_path_for_diagnostics(root_uri),\n"
    "                redact_git_urls_in_text(name),\n"
    "                safe_exception_text(e),\n"
    "            )\n"
)
_DROP_REF = _LOST_OLD_VERSION_LOG + (
    "            if registry.unregister(name) and dropped_names is not None:\n"
    "                dropped_names.add(name)\n"
)


@dataclass(frozen=True)
class Mutation:
    name: str
    edits: tuple[tuple[str, str, str], ...]  # (file, old, new)
    tests: tuple[str, ...]


MUTATIONS: tuple[Mutation, ...] = (
    Mutation(
        "M1 绕过 stdio EOF tap（子进程退出不驱动状态机收敛）",
        ((STDIO, _EOF_WRAP, "        read_stream = stdout\n"),),
        (T_STDIO + "::test_abefore_connect_and_on_enter_connected",),
    ),
    Mutation(
        "M2 重引 source-blind union 短路（list_changed 被全局 URI 并集挡掉）",
        ((COMPUTER, _HANDLER_BODY, _UNION_SHORTCUT),),
        (
            T_HANDLER + "::test_list_changed_restages_when_shared_uri_kept_by_other_source",
            T_WIRE + "::test_shared_skill_wire_lifecycle_removal_reinstall_noop",
        ),
    ),
    Mutation(
        "M3 物化直写 final（失败清理会摧毁已安装包）",
        ((STAGING, _STAGING_WORK, _STAGING_WORK_DIRECT),),
        (T_STAGING + "::test_stage_ex_mid_materialize_failure_preserves_old_package_bytes",),
    ),
    Mutation(
        "M4 回滚失败不 unregister（悬空 active ref 指向缺失路径）",
        ((STAGING, _DROP_REF, _LOST_OLD_VERSION_LOG),),
        (T_STAGING + "::test_stage_ex_swap_failure_with_lost_old_version_unregisters",),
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
    """KILLED 判据：**仅** pytest 返回 1（有用例失败）且短摘要确有各目标用例的 ``FAILED`` 行。

    ``returncode != 0`` 不足以证明变异被杀死（解释器缺失 / 收集错误 / 超时都会非 0）；只要求用例名
    出现在输出里也不够（收集错误 / setup 阶段 AttributeError 也会带上名字）。``FAILED <node>`` 行
    才说明目标用例本体真的失败（若变异让用例在断言前就崩，pytest 会把它列为 ERROR 而非 FAILED）。
    """
    out = proc.stdout + proc.stderr
    tail = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    if proc.returncode == 0:
        return "SURVIVED", tail
    if proc.returncode == 1:
        failed_lines = [line for line in out.splitlines() if line.startswith("FAILED ")]
        names = [t.rsplit("::", 1)[-1] for t in tests]
        if all(any(name in line for line in failed_lines) for name in names):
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
            print(f"BASELINE: ERROR(timeout>{_PYTEST_TIMEOUT_S}s) — {mutation.name}")
            return 1
        if proc.returncode != 0:
            tail = proc.stdout.strip().splitlines()[-1:] or [""]
            print(f"BASELINE: FAIL（{mutation.name} 的目标用例变异前即为红）| {tail[0]}")
            return 1
    print(f"BASELINE: OK（{len(MUTATIONS)} 条变异的目标用例子集各自全绿）")
    return 0


def main() -> int:
    # 每次都先做锚点唯一性校验：源码漂移时立即失败，避免半途 SETUP-FAIL / 误改无关片段。
    if check() != 0:
        return 1
    if "--check" in sys.argv[1:]:
        return 0
    try:
        import pytest  # noqa: F401
    except ImportError:
        print("pytest 不可用：请用项目 venv 运行（不要裸 python），否则变异会被误判。")
        return 2
    if baseline() != 0:
        return 1

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)
    failures: list[str] = []
    # 每次运行独立备份目录（per-PID）：并发 run / 并发 worktree 不互相覆盖；退出时整体清理。
    backup_dir = Path(tempfile.mkdtemp(prefix=f"mut323_{os.getpid()}_"))
    try:
        for mutation in MUTATIONS:
            backups: dict[str, tuple[str, Path]] = {}
            try:
                for rel, old, new in mutation.edits:
                    path = ROOT / rel
                    if rel not in backups:
                        tmp = backup_dir / f"{len(backups)}_{path.name}.bak"
                        shutil.copy2(path, tmp)
                        backups[rel] = (_digest(path), tmp)
                    text = path.read_text(encoding="utf-8")
                    if old not in text:
                        print(f"{mutation.name}: SETUP-FAIL ({rel})")
                        failures.append(mutation.name)
                        break
                    path.write_text(text.replace(old, new, 1), encoding="utf-8")
                else:
                    # 备份登记为「活跃」：子进程期间收到 SIGTERM/SIGINT 也能还原。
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
                        # 挂起不是 KILLED：记 ERROR 并继续下一条（源码由 finally 还原）。
                        print(f"{mutation.name}: ERROR(timeout>{_PYTEST_TIMEOUT_S}s)")
                        failures.append(mutation.name)
                        continue
                    status, tail = _classify(proc, mutation.tests)
                    print(f"{mutation.name}: {status} | {tail}")
                    if status != "KILLED":
                        failures.append(mutation.name)
            finally:
                for rel, (digest, tmp) in backups.items():
                    shutil.copy2(tmp, ROOT / rel)
                    assert _digest(ROOT / rel) == digest, f"restore failed: {rel}"
                    _ACTIVE_BACKUPS.pop(rel, None)
    finally:
        _restore_active()
        shutil.rmtree(backup_dir, ignore_errors=True)
    print(f"\nSUMMARY: {len(MUTATIONS) - len(failures)}/{len(MUTATIONS)} KILLED")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
