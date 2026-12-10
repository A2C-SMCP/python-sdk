#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
#313 settings 展示面（reason 轴 + 名字漏斗编码形态）的**可复现变异矩阵**（dev-only，不进 CI）。

背景：验收要求「去 decode-chain 判据 / 去 NFKC / 单字母用户名漏判 / 去 scp-like 支 / 去轮数耗尽
fail-closed / reason 回退散文-only / tokenizer 退化为空白切 / reason 顺序对调 / report reason 回退 /
分隔符折叠 / 去 drive-device 路径分支 / 只替换首个脏 token / 放宽路径判定 / 去 scp 预检 / 去 URL 拆分 /
去 device 检测 / 去端口剥离 / 用 shown rest 替代原始 token / 假 IPv6 / 后缀切片回归」各轴都必须让定向
用例转红。本脚本把每个不变量逐个注入为 mutation，运行对应定向用例，断言必须转红（KILLED）。全部
mutation 在 ``try/finally`` 内应用与还原，任何中断都会把源文件恢复原样；结束前逐字节校验还原成功。

运行（不要用 ``uv run``，避免在 worktree 内重建环境；本脚本会临时改写源码，勿与编辑/并发 run 同时进行）::

    python scripts/mutation_313_settings_display.py            # 应用变异并跑定向用例
    python scripts/mutation_313_settings_display.py --check    # 只读：校验各 old 片段仍唯一定位

进入变异循环前先跑 :func:`baseline`（每条变异的目标用例子集必须各自全绿，否则「失败」证明不了是变异
造成的）；子进程带硬超时（挂起不是 KILLED，且 ``finally`` 必须能还原）。备份目录按 PID 隔离
（``mut313d_<pid>_*``），结束逐文件 sha256 校验还原。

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
IDENTITY = "a2c_smcp/computer/skills/marketplace_identity.py"
RECOVERY = "a2c_smcp/computer/settings/recovery.py"
CLI_INIT = "a2c_smcp/computer/cli/commands/__init__.py"
CLI_PLUGIN = "a2c_smcp/computer/cli/commands/plugin.py"

T_REC = "tests/unit_tests/computer/settings/test_recovery.py"
T_ID = "tests/unit_tests/computer/skills/test_marketplace_identity.py"
T_INIT = "tests/unit_tests/computer/cli/test_commands_init.py"
T_SET = "tests/unit_tests/computer/cli/test_settings.py"
T_APPR = "tests/unit_tests/computer/cli/test_mcp_approval.py"
T_PLUGIN = "tests/unit_tests/computer/cli/test_plugin.py"

_REDACT_CHECK = """    if decode_chain_any(shown, has_credential_shape):
        return REDACTED_GIT_SOURCE
    return shown"""


@dataclass(frozen=True)
class Mutation:
    name: str
    edits: tuple[tuple[str, str, str], ...]  # (file, old, new)
    tests: tuple[str, ...]


MUTATIONS: tuple[Mutation, ...] = (
    Mutation(
        "M1 去掉主漏斗 decode-chain 判据（redact_ledger_key 回退漏斗原值）",
        ((IDENTITY, _REDACT_CHECK, "    return shown"),),
        (
            T_ID + "::test_redact_ledger_key_matrix",
            T_REC + "::test_marketplace_name_fails_closed_on_encoded_userinfo_shape",
        ),
    ),
    Mutation(
        "M2 has_credential_shape 用默认盘符剥离（x:pw@host 单字母用户名漏判）",
        (
            (
                GIT_URL,
                "    return has_userinfo_shape(text, strip_windows_prefixes=False) or has_scp_like_source(text)",
                "    return has_userinfo_shape(text) or has_scp_like_source(text)",
            ),
        ),
        (T_REC + "::test_marketplace_name_fails_closed_on_single_letter_username",),
    ),
    Mutation(
        "M3 decode_chain 去 NFKC（全角形态漏判）",
        (
            (
                GIT_URL,
                '        decoded = unicodedata.normalize("NFKC", unquote(current))',
                "        decoded = unquote(current)",
            ),
        ),
        (T_REC + "::test_marketplace_name_fails_closed_on_encoded_userinfo_shape",),
    ),
    Mutation(
        "M4 has_credential_shape 去 scp-like 支（encoded user 位 PAT 漏判）",
        (
            (
                GIT_URL,
                "    return has_userinfo_shape(text, strip_windows_prefixes=False) or has_scp_like_source(text)",
                "    return has_userinfo_shape(text, strip_windows_prefixes=False)",
            ),
        ),
        (
            T_REC + "::test_marketplace_name_fails_closed_on_encoded_userinfo_shape",
            T_ID + "::test_redact_ledger_key_matrix",
        ),
    ),
    Mutation(
        "M5 去掉轮数耗尽 fail-closed（>10 层编码漏判）",
        (
            (
                GIT_URL,
                '        return len(forms) > _MAX_CREDENTIAL_DECODE_ROUNDS and "%" in forms[-1]',
                "        return False",
            ),
        ),
        (T_REC + "::test_marketplace_name_deep_percent_layers",),
    ),
    Mutation(
        "M6 format_settings_errors 不回 reason 轴（readRoots reason 原值）",
        ((CLI_INIT, "        reason = sanitize_settings_reason(reason)", "        reason = reason"),),
        (T_INIT + "::test_format_settings_errors_redacts_read_roots_reason_userinfo",),
    ),
    Mutation(
        "M7 reason tokenizer 退化为纯空白切（空白劈开 userinfo 泄漏）",
        (
            (
                RECOVERY,
                '_REASON_SPAN_RE = re.compile(r"\'(?:[^\'\\\\]|\\\\.)*\'|\\"(?:[^\\"\\\\]|\\\\.)*\\"|\\S+")',
                '_REASON_SPAN_RE = re.compile(r"\\S+")',
            ),
        ),
        (T_REC + "::test_sanitize_settings_reason_fails_closed_per_token",),
    ),
    Mutation(
        "M8 reason 先判后漏斗 + 字面 URL 豁免（path 段凭据经散文漏斗保留）",
        (
            (
                RECOVERY,
                """    shown = sanitize_marketplace_text(token)
    return REDACTED_GIT_SOURCE if _shown_has_userinfo(token, shown) else shown""",
                """    if "://" in token and _has_userinfo_shape(token, strip_windows_prefixes=False):
        return sanitize_marketplace_text(token)
    return REDACTED_GIT_SOURCE if _shown_has_userinfo(token, token) else sanitize_marketplace_text(token)""",
            ),
        ),
        (T_REC + "::test_sanitize_settings_reason_fails_closed_per_token",),
    ),
    Mutation(
        "M9 report reason 回退散文-only（marketplace 第二 sink 泄漏）",
        (
            (
                RECOVERY,
                "    reason = sanitize_settings_reason(error.reason)",
                "    reason = sanitize_marketplace_text(error.reason)",
            ),
        ),
        (T_REC + "::test_marketplace_declaration_errors_redacts_encoded_reason",),
    ),
    Mutation(
        "M10 reason 分隔符折叠（split/join）",
        ((RECOVERY, '    return scrub_diagnostic_chars("".join(parts))', '    return scrub_diagnostic_chars(" ".join(parts))'),),
        (T_REC + "::test_sanitize_settings_reason_preserves_separators",),
    ),
    Mutation(
        "M11 去掉 drive/device 路径分支（Windows 路径整 token 被吞）",
        (
            (
                RECOVERY,
                """    path_value = _windows_path_value_token(token)
    if path_value is not None:
        raw, quote = path_value
        safe = _sanitize_windows_path_value(raw)
        # 引号 token 原样由 ``{value!r}`` 生成，安全值也按 repr 重排以保持一致（反斜杠 / 引号转义）。
        return repr(safe) if quote is not None else safe
""",
                "",
            ),
        ),
        (
            T_REC + "::test_sanitize_settings_reason_keeps_drive_path_readable",
            T_REC + "::test_sanitize_settings_reason_keeps_device_path_readable",
        ),
    ),
    Mutation(
        "M12 只替换首个脏 token（命中即 break）",
        (
            (
                RECOVERY,
                "        parts.append(_sanitize_reason_token(match.group(0)))",
                "        parts.append(_sanitize_reason_token(match.group(0)))\n        break",
            ),
        ),
        (T_REC + "::test_sanitize_settings_reason_redacts_every_dirty_token",),
    ),
    Mutation(
        "M13 放宽路径判定（字母+: 即按路径，单字母用户名漏判）",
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
        "M14 去路径分支 scp 预检（user 位 PAT 经盘符漏判）",
        (
            (
                RECOVERY,
                """    if _decode_chain_any(stripped, _has_scp_like_source):
        return REDACTED_GIT_SOURCE
""",
                "",
            ),
        ),
        (T_REC + "::test_sanitize_settings_reason_redacts_credential_drive_path",),
    ),
    Mutation(
        "M15 URL 不拆 authority/rest（path 普通 @ 被整条误遮）",
        (
            (
                RECOVERY,
                '    if "://" not in shown:\n        return _decode_chain_any(shown, _has_credential_shape)',
                "    if True:\n        return _decode_chain_any(shown, _has_credential_shape)",
            ),
        ),
        (T_REC + "::test_sanitize_settings_reason_keeps_url_path_at_readable",),
    ),
    Mutation(
        "M16 去 device 前缀检测（\\\\?\\ 路径被散文漏斗吞）",
        ((RECOVERY, "    if _WINDOWS_DEVICE_PREFIX_RE.match(raw):\n        return raw, quote\n", ""),),
        (T_REC + "::test_sanitize_settings_reason_keeps_device_path_readable",),
    ),
    Mutation(
        "M17 不剥端口（非默认端口 path-@ 误遮）",
        ((RECOVERY, '    portless = re.sub(r":\\d+$", "", authority)', "    portless = authority"),),
        (T_REC + "::test_sanitize_settings_reason_keeps_url_path_at_readable",),
    ),
    Mutation(
        "M18 跨段复核用 shown rest（query/fragment 的 @ 已被漏斗丢弃）",
        (
            (
                RECOVERY,
                '    return _decode_chain_any(raw_rest, lambda form: "@" in form or _has_credential_shape(form))',
                '    return _decode_chain_any(rest, lambda form: "@" in form or _has_credential_shape(form))',
            ),
        ),
        (T_REC + "::test_sanitize_settings_reason_fails_closed_per_token",),
    ),
    Mutation(
        "M19 假 IPv6 校验（字符集正则，[dead:cafe] 冒充 + scope-id 误伤）",
        (
            (
                RECOVERY,
                """    if portless.startswith("[") and portless.endswith("]"):
        try:
            ipaddress.IPv6Address(portless[1:-1])
        except ValueError:
            pass
        else:
            return False""",
                '    if re.fullmatch(r"\\[[0-9A-Fa-f:.]+\\]", portless):\n        return False',
            ),
        ),
        (
            T_REC + "::test_sanitize_settings_reason_fails_closed_per_token",
            T_REC + "::test_sanitize_settings_reason_keeps_url_path_at_readable",
        ),
    ),
    Mutation(
        "M20 后缀切片回归（scp 检测 O(n²)）",
        (
            (
                GIT_URL,
                '    return any(_SCP_LIKE_DETECT_RE.match(segment) for segment in re.split(r"[/\\\\]", text))',
                """    for index in range(len(text)):
        if index == 0 or text[index - 1] in "/\\\\":
            if _SCP_LIKE_DETECT_RE.match(text[index:]):
                return True
    return False""",
            ),
        ),
        (T_REC + "::test_scp_like_detect_is_linear",),
    ),
    Mutation(
        "M21 绕开 scp 预检（线性锁正对照空转）",
        ((RECOVERY, "    if _decode_chain_any(stripped, _has_scp_like_source):", "    if False:"),),
        (T_REC + "::test_scp_like_detect_is_linear",),
    ),
    Mutation(
        "M22 scp 探测要求非空 path（user@host: / @host:/abs 漏判）",
        (
            (
                GIT_URL,
                '_SCP_LIKE_DETECT_RE = re.compile(r"^[^\\s/@\\\\:]+@[^\\s/@\\\\:]+:")',
                '_SCP_LIKE_DETECT_RE = re.compile(r"^[^\\s/@\\\\:]+@[^\\s/@\\\\:]+:.+")',
            ),
        ),
        (T_REC + "::test_sanitize_settings_reason_redacts_credential_drive_path",),
    ),
    Mutation(
        "M23 plugin list pid 回退原值（手编账本 pid 逐字上屏）",
        (
            (
                CLI_PLUGIN,
                '            {"id": redact_plugin_id_for_display(pid), "enabled": enabled, "scopes": scopes, "mcpServers": deps}',
                '            {"id": pid, "enabled": enabled, "scopes": scopes, "mcpServers": deps}',
            ),
        ),
        (T_PLUGIN + "::test_plugin_list_redacts_hand_edited_pid",),
    ),
    Mutation(
        "M24 pid 漏斗 plugin 段不脱敏（credential 判据丢失）",
        (
            (
                IDENTITY,
                "    shown_plugin = REDACTED_GIT_SOURCE if credential_like_text(plugin) else plugin",
                "    shown_plugin = plugin",
            ),
        ),
        (T_PLUGIN + "::test_plugin_list_redacts_hand_edited_pid",),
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
    backup_dir = Path(tempfile.mkdtemp(prefix=f"mut313d_{os.getpid()}_"))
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
