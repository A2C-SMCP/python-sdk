#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
#329（#313 边界硬化）的**可复现变异矩阵**（dev-only，不进 CI）。

覆盖三条不变量的关键分支：

- **A1** `sanitize_path_for_diagnostics` 早退分支的 decode-chain 判据（去判据 / 去 scp-like 支 / 去 NFKC）；
- **B1** reason 轴 username-only 编码 authority 的 `@` 复核；
- **C1** drive 路径判定的「字母 + : + 首个 @ 前有分隔符」精确性（放宽即让单字母用户名漏判）。

全部 mutation 在 ``try/finally`` 内应用与还原，任何中断都会把源文件恢复原样；结束前逐字节校验还原
（raise 式，``python -O`` 下仍生效）。

运行（不要用 ``uv run``，避免在 worktree 内重建环境；本脚本会临时改写源码，勿与编辑/并发 run 同时进行）::

    python scripts/mutation_329_boundary_hardening.py            # 应用变异并跑定向用例
    python scripts/mutation_329_boundary_hardening.py --check    # 只读：校验各 old 片段仍唯一定位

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
_PYTEST_TIMEOUT_S = 300

GIT_URL = "a2c_smcp/utils/git_url.py"
RECOVERY = "a2c_smcp/computer/settings/recovery.py"

T_GIT = "tests/unit_tests/utils/test_git_url.py"
T_MANIFEST = "tests/unit_tests/computer/skills/test_manifest.py"
T_REC = "tests/unit_tests/computer/settings/test_recovery.py"
T_SET = "tests/unit_tests/computer/cli/test_settings.py"


@dataclass(frozen=True)
class Mutation:
    name: str
    edits: tuple[tuple[str, str, str], ...]  # (file, old, new)
    tests: tuple[str, ...]


MUTATIONS: tuple[Mutation, ...] = (
    Mutation(
        "M1 去 A1 早退分支 decode-chain 判据（编码形态回显）",
        (
            (
                GIT_URL,
                """        if decode_chain_any(escaped, _has_path_credential_shape):
            return REDACTED_GIT_SOURCE
        return escaped""",
                "        return escaped",
            ),
        ),
        (
            T_GIT + "::test_path_sanitizer_fails_closed_on_encoded_credential_shape",
            T_MANIFEST + "::test_marketplace_manifest_error_redacts_encoded_credential_path",
        ),
    ),
    Mutation(
        "M2 A1 判据去 scp-like 支（encoded user 位 PAT 漏判）",
        (
            (
                GIT_URL,
                "    return has_userinfo_shape(form, strip_windows_prefixes=False) or has_scp_like_source(form)",
                "    return has_userinfo_shape(form, strip_windows_prefixes=False)",
            ),
        ),
        (
            T_GIT + "::test_path_sanitizer_fails_closed_on_encoded_credential_shape",
            T_GIT + "::test_path_sanitizer_masks_mixed_marker_credentials",
        ),
    ),
    Mutation(
        "M3 A1 判据去 NFKC（全角形态漏判）",
        (
            (
                GIT_URL,
                '        decoded = unicodedata.normalize("NFKC", unquote(current))',
                "        decoded = unquote(current)",
            ),
        ),
        (
            T_GIT + "::test_path_sanitizer_fails_closed_on_encoded_credential_shape",
            T_GIT + "::test_path_sanitizer_masks_mixed_marker_credentials",
        ),
    ),
    Mutation(
        "M4 去 B1 username-only 编码 authority 复核（两轴口径分叉）",
        (
            (
                RECOVERY,
                """    if _decode_chain_any(portless, lambda form: "@" in form):
        return True
""",
                "",
            ),
        ),
        (
            T_REC + "::test_name_and_reason_both_redact_username_only_encoded_authority",
            T_REC + "::test_sanitize_settings_reason_fails_closed_per_token",
        ),
    ),
    Mutation(
        "M5 放宽 drive 路径判定（字母+: 即按路径，单字母用户名漏判）",
        (
            (
                RECOVERY,
                '    return (raw, quote) if any(sep in head for sep in ("/", "\\\\")) else None',
                "    return raw, quote",
            ),
        ),
        (T_REC + "::test_sanitize_settings_reason_fails_closed_per_token",),
    ),
    Mutation(
        "M6 段级判据去 decode-chain（混合形态漏判）",
        (
            (
                GIT_URL,
                "    if decode_chain_any(segment, _has_segment_credential_shape):",
                "    if _has_segment_credential_shape(segment):",
            ),
        ),
        (T_GIT + "::test_path_sanitizer_masks_mixed_marker_credentials",),
    ),
    Mutation(
        "M7 去控制字符整值复核（转义引入段边界后漏判）",
        (
            (
                GIT_URL,
                """    if escaped != path and decode_chain_any(escaped, _has_path_credential_shape):
        # 控制字符转义会引入 `\\` 并被当成段边界（`alice:pw\\x01@host`）→ 段判据会被拆开；
        # 转义后先整值判一次，命中即整值占位（不保留结构，优先不泄漏）。
        return REDACTED_GIT_SOURCE
""",
                "",
            ),
        ),
        (T_GIT + "::test_path_sanitizer_masks_mixed_marker_credentials",),
    ),
    Mutation(
        "M8 路径语境不剥盘符（干净编码 drive 误遮）",
        (
            (
                GIT_URL,
                "    return _has_segment_credential_shape(_strip_path_drive(form))",
                "    return _has_segment_credential_shape(form)",
            ),
        ),
        (T_GIT + "::test_path_sanitizer_keeps_clean_encoded_drive_and_uri",),
    ),
    Mutation(
        "M9 段/authority 剥盘符回归（单字母用户名漏判）",
        (
            (
                GIT_URL,
                "    return has_userinfo_shape(form, strip_windows_prefixes=False) or has_scp_like_source(form)",
                "    return has_userinfo_shape(form, strip_windows_prefixes=True) or has_scp_like_source(form)",
            ),
        ),
        (T_GIT + "::test_path_sanitizer_masks_single_letter_username",),
    ),
    Mutation(
        "M10 URL 分支未锚定（token 中间 `://` 前缀凭据漏判）",
        (
            (
                GIT_URL,
                "    if _URL_FORM_RE.match(form):",
                '    if re.search(r"[A-Za-z][A-Za-z0-9+.-]*://", form):',
            ),
        ),
        (T_GIT + "::test_path_sanitizer_masks_credentials_before_mid_url",),
    ),
    Mutation(
        "M11 去 URL 跨段复核（authority 编码冒号 + rest @ 漏判）",
        (
            (
                GIT_URL,
                """        portless = re.sub(r":\\d+$", "", authority)
        if _authority_has_nonport_colon(portless):
            return decode_chain_any(rest, lambda f: "@" in f)
        return False""",
                "        return False",
            ),
        ),
        (T_GIT + "::test_path_sanitizer_fails_closed_on_cross_segment_url",),
    ),
)

_ACTIVE_BACKUPS: dict[str, tuple[str, Path]] = {}


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _restore_active() -> None:
    for rel, (digest, tmp) in list(_ACTIVE_BACKUPS.items()):
        shutil.copy2(tmp, ROOT / rel)
        if _digest(ROOT / rel) != digest:
            raise RuntimeError(f"restore failed: {rel}")
        _ACTIVE_BACKUPS.pop(rel, None)


def _sig_handler(signum: int, _frame: object) -> None:
    _restore_active()
    raise SystemExit(128 + signum)


def _classify(proc: subprocess.CompletedProcess[str], tests: tuple[str, ...]) -> tuple[str, str]:
    """KILLED 判据：**仅** pytest 返回 1（有用例失败）且输出确实列出目标用例失败。"""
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
    if check() != 0:
        return 1
    if "--check" in sys.argv[1:]:
        return 0
    try:
        import pytest  # noqa: F401
    except ImportError:
        print("pytest 不可用：请用项目 venv 运行（不要 uv run / 不要裸 python），否则变异会被误判。")
        return 2
    if baseline() != 0:
        return 1

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)
    failures: list[str] = []
    backup_dir = Path(tempfile.mkdtemp(prefix=f"mut329d_{os.getpid()}_"))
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
                    if _digest(ROOT / rel) != digest:
                        raise RuntimeError(f"restore failed: {rel}")
                    _ACTIVE_BACKUPS.pop(rel, None)
    finally:
        _restore_active()
        shutil.rmtree(backup_dir, ignore_errors=True)
    print(f"\nSUMMARY: {len(MUTATIONS) - len(failures)}/{len(MUTATIONS)} KILLED")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
