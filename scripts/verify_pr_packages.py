#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载并深度审查 Melody Alpha 插件市场里的安装包。

这是继 ``validate_index.py`` 静态结构校验之后的第二层 CI 防线：

- PR 模式（``--base <git-ref>``）只审查本次新增或修改的条目；
- 全量模式（``--all``）审查当前 ``index.json`` 里的全部条目；
- 校验版本只能前进、禁止同版本静默换包；
- 流式下载 .zip、核对 SHA-256；
- 按宿主的安全闸门检查 ZIP 路径、体积、文件类型与 Zip-Bomb；
- 用 ``tomllib`` 解析包内 ``plugin.toml``，防止索引隐藏真实权限；
- 无论通过还是失败都输出中文 Markdown 审查报告。

只依赖 Python 3.11+ 标准库（``tomllib``、``zipfile``、``hashlib``、
``urllib.request``、``json`` 等），不引入第三方依赖。

用法：
    python3 scripts/verify_pr_packages.py --base origin/main --report-file pr-review-report.md
    python3 scripts/verify_pr_packages.py --all --report-file pr-review-report.md
    python3 scripts/verify_pr_packages.py --all --allow-local-url  # 本地测试
"""

from __future__ import annotations

import argparse
import hashlib
import html
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - 3.11+ 是硬要求
    tomllib = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX = ROOT / "index.json"

MAX_PACKAGE_BYTES = 32 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_ZIP_ENTRIES = 64
MAX_MANIFEST_BYTES = 256 * 1024
MAX_ENTRY_BYTES = 64 * 1024 * 1024
MAX_SEGMENT_BYTES = 255
MAX_SIDECAR_ENTRIES = 16
MAX_SIDECAR_KEY_LEN = 64
MAX_ENTRY_PATH_LEN = 512
DOWNLOAD_TIMEOUT = 30
CHUNK_SIZE = 64 * 1024
DEFAULT_ENTRY = "plugin.wasm"
RUNTIME_TIERS = ("wasm", "sidecar")

PERMISSION_BOOL_KEYS = (
    "fs_read",
    "fs_write",
    "kv",
    "notifications",
    "process_exec",
    "pty",
    "background_daemon",
    "local_server",
    "os_automation",
)
PERMISSION_LIST_KEYS = ("http_domains", "bus_invoke")
PERMISSION_ORDER = (
    "fs_read",
    "fs_write",
    "http_domains",
    "kv",
    "notifications",
    "process_exec",
    "pty",
    "background_daemon",
    "local_server",
    "os_automation",
    "bus_invoke",
)
HIGH_RISK_KEYS = (
    "fs_write",
    "process_exec",
    "pty",
    "background_daemon",
    "local_server",
    "os_automation",
    "http_domains",
)

SIDECAR_KEY_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$")
ENTRY_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")

SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z.-]+))?"
    r"(?:\+([0-9A-Za-z.-]+))?$"
)
IDENTIFIER_RE = re.compile(r"^[0-9A-Za-z-]+$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class VerificationError(Exception):
    """单个插件或全局校验失败。"""


class PermissionMismatch(VerificationError):
    """索引权限与包内权限不一致；携带清单侧权限供报告高亮。"""

    def __init__(self, message: str, manifest_permissions: dict[str, Any]):
        super().__init__(message)
        self.manifest_permissions = manifest_permissions


@dataclass
class PackageFacts:
    permissions: dict[str, Any]
    manifest_permissions: dict[str, Any]
    entry_name: str
    file_count: int
    declared_bytes: int
    actual_bytes: int
    runtime_tier: str = "wasm"
    sidecar_entries: dict[str, str] = field(default_factory=dict)


@dataclass
class EntryAudit:
    entry_id: str
    version: str
    base_version: str | None
    mode: str
    permissions: dict[str, Any] = field(default_factory=dict)
    manifest_permissions: dict[str, Any] = field(default_factory=dict)
    runtime_tier: str = "wasm"
    package_size: int | None = None
    expected_sha256: str = ""
    actual_sha256: str = ""
    sha256_ok: bool | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return not self.errors

    @property
    def version_note(self) -> str:
        if self.mode == "all":
            return self.version
        if self.base_version is None:
            return f"新增 {self.version}"
        if self.base_version == self.version:
            return f"{self.version}（版本未变）"
        return f"{self.base_version} → {self.version}"


def parse_semver(text: str) -> tuple[int, int, int, list[str]]:
    """解析严格语义化版本，返回 (major, minor, patch, prerelease)。"""
    if not isinstance(text, str) or not text or len(text) > 64:
        raise VerificationError(f"版本号不合法：`{text}`")
    match = SEMVER_RE.fullmatch(text)
    if match is None:
        raise VerificationError(f"版本号不是严格语义化版本：`{text}`")
    major, minor, patch, prerelease, build = match.groups()

    prerelease_parts: list[str] = []
    if prerelease:
        for part in prerelease.split("."):
            if not part or IDENTIFIER_RE.fullmatch(part) is None:
                raise VerificationError(f"版本号预发布段不合法：`{text}`")
            if part.isdigit() and len(part) > 1 and part.startswith("0"):
                raise VerificationError(f"版本号预发布段不能有前导零：`{text}`")
            prerelease_parts.append(part)

    if build:
        for part in build.split("."):
            if not part or IDENTIFIER_RE.fullmatch(part) is None:
                raise VerificationError(f"版本号构建段不合法：`{text}`")

    return int(major), int(minor), int(patch), prerelease_parts


def compare_semver(left: str, right: str) -> int:
    """比较两个语义化版本；忽略构建元数据，返回 -1 / 0 / 1。"""
    left_major, left_minor, left_patch, left_pre = parse_semver(left)
    right_major, right_minor, right_patch, right_pre = parse_semver(right)

    left_core = (left_major, left_minor, left_patch)
    right_core = (right_major, right_minor, right_patch)
    if left_core != right_core:
        return 1 if left_core > right_core else -1

    if not left_pre and not right_pre:
        return 0
    if not left_pre:
        return 1
    if not right_pre:
        return -1

    for left_part, right_part in zip(left_pre, right_pre):
        if left_part == right_part:
            continue
        left_numeric = left_part.isdigit()
        right_numeric = right_part.isdigit()
        if left_numeric and right_numeric:
            return 1 if int(left_part) > int(right_part) else -1
        if left_numeric != right_numeric:
            return -1 if left_numeric else 1
        return 1 if left_part > right_part else -1

    if len(left_pre) == len(right_pre):
        return 0
    return 1 if len(left_pre) > len(right_pre) else -1


def normalize_permissions(raw: Any, source: str) -> dict[str, Any]:
    """按宿主 PermissionSpec 归一化 11 项权限，并做严格类型检查。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise VerificationError(f"{source} 的 permissions 必须是 JSON/TOML 对象")

    normalized: dict[str, Any] = {}
    for key in PERMISSION_BOOL_KEYS:
        value = raw.get(key, False)
        if type(value) is not bool:
            raise VerificationError(f"{source} 的 permissions.{key} 必须是布尔值")
        normalized[key] = value

    for key in PERMISSION_LIST_KEYS:
        value = raw.get(key, [])
        if not isinstance(value, list):
            raise VerificationError(f"{source} 的 permissions.{key} 必须是数组")
        if any(not isinstance(item, str) for item in value):
            raise VerificationError(f"{source} 的 permissions.{key} 只能包含字符串")
        normalized[key] = list(value)

    return normalized


def is_valid_sidecar_key(key: str) -> bool:
    """与宿主 is_valid_sidecar_key 保持一致。"""
    return (
        1 <= len(key) <= MAX_SIDECAR_KEY_LEN
        and SIDECAR_KEY_RE.fullmatch(key) is not None
    )


def is_safe_relative_path(path: str) -> bool:
    """与宿主 is_safe_relative_path 对齐的包内相对路径检查。"""
    if not path or len(path) > MAX_ENTRY_PATH_LEN:
        return False
    if path.startswith("/") or "\\" in path or ":" in path:
        return False
    if any(ord(char) < 32 for char in path):
        return False
    if ENTRY_PATH_RE.fullmatch(path) is None:
        return False
    for part in path.split("/"):
        if part in (".", ".."):
            return False
        if len(part.encode("utf-8")) > MAX_SEGMENT_BYTES:
            return False
    return True


def normalize_runtime_tier(raw: Any, source: str) -> str:
    """归一化运行时档位：缺省为 wasm，未知值直接拒绝。"""
    if raw is None:
        return "wasm"
    if not isinstance(raw, str) or raw not in RUNTIME_TIERS:
        raise VerificationError(
            f"{source} 的 runtime_tier 只能是 `wasm` 或 `sidecar`"
        )
    return raw


def normalize_sidecar_entries(raw: Any, source: str) -> dict[str, str]:
    """校验旁路进程映射（逻辑名 → 包内相对路径）。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise VerificationError(
            f"{source} 的 sidecar_entries 必须是对象（逻辑名 → 包内相对路径）"
        )
    if len(raw) > MAX_SIDECAR_ENTRIES:
        raise VerificationError(
            f"{source} 的 sidecar_entries 最多 {MAX_SIDECAR_ENTRIES} 项"
        )
    entries: dict[str, str] = {}
    for key, path in raw.items():
        if not isinstance(key, str) or not is_valid_sidecar_key(key):
            raise VerificationError(
                f"{source} 的 sidecar_entries 逻辑名非法：`{key}`"
            )
        if not isinstance(path, str):
            raise VerificationError(
                f"{source} 的 sidecar_entries.{key} 必须是字符串路径"
            )
        if not is_safe_relative_path(path):
            raise VerificationError(
                f"{source} 的 sidecar_entries.{key} 不是包内安全相对路径：`{path}`"
            )
        entries[key] = path
    return entries


def compare_permissions(
    index_permissions: dict[str, Any],
    manifest_permissions: dict[str, Any],
) -> None:
    """严格比对索引声明与包内清单，防止索引隐藏真实权限。"""
    differences: list[str] = []
    for key in PERMISSION_ORDER:
        index_value = index_permissions.get(key)
        manifest_value = manifest_permissions.get(key)
        if index_value != manifest_value:
            differences.append(
                f"{key}: plugin.toml={json.dumps(manifest_value, ensure_ascii=False)}"
                f" / index.json={json.dumps(index_value, ensure_ascii=False)}"
            )
    if differences:
        raise PermissionMismatch(
            "权限声明不一致（防止权限欺骗）：" + "；".join(differences),
            manifest_permissions,
        )


def parse_index_text(text: str, label: str) -> list[dict[str, Any]]:
    """解析索引 JSON，返回 plugins；同时拒绝重复 id。"""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise VerificationError(
            f"{label} JSON 解析失败：第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}"
        ) from exc

    if not isinstance(data, dict):
        raise VerificationError(f"{label} 顶层必须是 JSON 对象")
    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        raise VerificationError(f"{label} 的 `plugins` 必须是数组")

    seen: set[str] = set()
    for index, entry in enumerate(plugins):
        if not isinstance(entry, dict):
            raise VerificationError(f"{label}.plugins[{index}] 必须是 JSON 对象")
        plugin_id = entry.get("id")
        if not isinstance(plugin_id, str) or not plugin_id:
            raise VerificationError(f"{label}.plugins[{index}] 缺少合法的 id")
        if plugin_id in seen:
            raise VerificationError(f"{label} 中存在重复 id：`{plugin_id}`")
        seen.add(plugin_id)

    return plugins


def load_index_file(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise VerificationError(f"索引文件不存在：{path}") from exc
    except OSError as exc:
        raise VerificationError(f"读取索引失败：{path}：{exc}") from exc
    return parse_index_text(text, str(path))


def load_base_index(
    base_ref: str, repo_root: Path | None = None
) -> list[dict[str, Any]]:
    repo_root = repo_root or ROOT
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{base_ref}:index.json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise VerificationError(
            f"无法读取 base 索引 `{base_ref}:index.json`：{exc}"
        ) from exc

    if result.returncode != 0:
        detail = (result.stderr or "").strip() or "git show 返回非零退出码"
        raise VerificationError(
            f"无法读取 base 索引 `{base_ref}:index.json`：{detail}"
        )
    return parse_index_text(result.stdout, f"{base_ref}:index.json")


def select_entries(
    current_plugins: list[dict[str, Any]],
    base_plugins: list[dict[str, Any]] | None,
    mode: str,
) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """选出需要审查的条目；PR 模式只取新增或修改的条目。"""
    if mode == "all":
        return [(entry, None) for entry in current_plugins]

    if base_plugins is None:
        raise VerificationError("PR 模式缺少 base 索引")
    base_by_id = {entry["id"]: entry for entry in base_plugins}
    selected: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for entry in current_plugins:
        base_entry = base_by_id.get(entry["id"])
        if base_entry is None or base_entry != entry:
            selected.append((entry, base_entry))
    return selected


def check_version_rules(
    entry: dict[str, Any],
    base_entry: dict[str, Any] | None,
    mode: str,
) -> None:
    """禁止版本回退与同版本静默换包。"""
    if mode == "all" or base_entry is None:
        return

    old_version = base_entry.get("version")
    new_version = entry.get("version")
    if not isinstance(old_version, str) or not isinstance(new_version, str):
        raise VerificationError("base 或当前条目缺少合法的 version")

    # 即使版本号没变，也要先确认它是合法语义化版本，避免用非法字符串绕过比较。
    parse_semver(old_version)
    parse_semver(new_version)

    if old_version == new_version:
        old_url = str(base_entry.get("download_url") or "")
        new_url = str(entry.get("download_url") or "")
        old_sha = str(base_entry.get("sha256") or "").lower()
        new_sha = str(entry.get("sha256") or "").lower()
        if old_url != new_url or old_sha != new_sha:
            raise VerificationError(
                f"同版本号静默换包：version `{new_version}` 未变，"
                "但 download_url 或 sha256 发生变化；必须提升 version"
            )
        return

    if compare_semver(new_version, old_version) <= 0:
        raise VerificationError(
            f"版本回退：`{old_version}` → `{new_version}`，"
            "新版本必须按语义化版本严格大于旧版本"
        )


def validate_download_url(url: str, allow_local_url: bool, *, require_zip: bool = True) -> None:
    if not isinstance(url, str) or not url:
        raise VerificationError("download_url 不能为空")
    if any(char.isspace() for char in url) or "\\" in url:
        raise VerificationError("download_url 不能包含空白或反斜杠")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise VerificationError(f"download_url 不合法：{exc}") from exc

    if parts.scheme == "https":
        if not parts.netloc:
            raise VerificationError("download_url 缺少域名")
    elif allow_local_url and parts.scheme == "file":
        if parts.netloc not in ("", "localhost") or not parts.path.startswith("/"):
            raise VerificationError("本地 file:// 只允许绝对路径")
    elif allow_local_url and parts.scheme == "http" and parts.hostname == "127.0.0.1":
        pass
    else:
        hint = "（本地测试可加 --allow-local-url 放行 file:// 与 http://127.0.0.1）"
        raise VerificationError(f"download_url 必须是 https:// 地址{hint}")

    if require_zip and not parts.path.lower().endswith(".zip"):
        raise VerificationError("download_url 非空时必须指向 `.zip` 安装包")


def require_download_fields(entry: dict[str, Any]) -> tuple[str, str]:
    url = entry.get("download_url")
    if not isinstance(url, str) or not url:
        raise VerificationError("download_url 不能为空")
    sha256 = entry.get("sha256")
    if not isinstance(sha256, str) or SHA256_RE.fullmatch(sha256) is None:
        raise VerificationError("sha256 必须是非空的 64 位十六进制字符串")
    return url, sha256.lower()


def download_package(url: str, allow_local_url: bool) -> tuple[Path, int]:
    """流式下载 .zip，严格限制 32 MiB 与 30 秒。"""
    validate_download_url(url, allow_local_url)

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "melody-alpha-plugin-review/1.0",
            "Accept-Encoding": "identity",
        },
    )
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix="melody-review-", suffix=".zip"
    )
    os.close(file_descriptor)
    path = Path(temporary_name)

    try:
        total = 0
        deadline = time.monotonic() + DOWNLOAD_TIMEOUT
        with path.open("wb") as output:
            try:
                with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
                    final_url = response.geturl()
                    validate_download_url(
                        final_url, allow_local_url, require_zip=False
                    )
                    content_length = response.headers.get("Content-Length")
                    if content_length:
                        try:
                            if int(content_length) > MAX_PACKAGE_BYTES:
                                raise VerificationError(
                                    f"安装包声明大小 {content_length} 字节，"
                                    f"超过上限 {MAX_PACKAGE_BYTES} 字节"
                                )
                        except ValueError:
                            pass

                    while True:
                        chunk = response.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_PACKAGE_BYTES:
                            raise VerificationError(
                                f"安装包超过 {MAX_PACKAGE_BYTES} 字节上限，已中止下载"
                            )
                        if time.monotonic() > deadline:
                            raise VerificationError("下载超过 30 秒超时限制，已中止")
                        output.write(chunk)
            except urllib.error.HTTPError as exc:
                raise VerificationError(
                    f"下载失败：HTTP {exc.code} {exc.reason}（{url}）"
                ) from exc
            except urllib.error.URLError as exc:
                raise VerificationError(f"下载失败：{exc.reason}（{url}）") from exc
            except (TimeoutError, http.client.HTTPException, OSError) as exc:
                raise VerificationError(f"下载失败：{exc}（{url}）") from exc

        if total == 0:
            raise VerificationError("下载到的安装包是空文件")
        return path, total
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK_SIZE), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def validate_zip_path(name: str) -> None:
    """按宿主规则校验 ZIP 条目路径。"""
    if not name:
        raise VerificationError("ZIP 中存在空路径条目")
    if name.startswith("/") or name.startswith("\\"):
        raise VerificationError(f"ZIP 条目不允许绝对路径：`{name}`")
    if "\\" in name:
        raise VerificationError(f"ZIP 条目不允许反斜杠：`{name}`")
    if ":" in name:
        raise VerificationError(f"ZIP 条目不允许包含冒号：`{name}`")
    if "\x00" in name:
        raise VerificationError("ZIP 条目路径包含 NUL")
    if any(ord(char) < 32 for char in name):
        raise VerificationError(f"ZIP 条目路径包含控制字符：`{name!r}`")
    if name.endswith(" "):
        raise VerificationError(f"ZIP 条目路径不允许末尾空格：`{name}`")

    raw = name[:-1] if name.endswith("/") else name
    if not raw:
        raise VerificationError("ZIP 中存在空路径条目")
    for part in raw.split("/"):
        if not part:
            raise VerificationError(f"ZIP 条目路径包含空段：`{name}`")
        if part in (".", ".."):
            raise VerificationError(f"ZIP 条目路径包含 `.` 或 `..`：`{name}`")
        if part.endswith(" "):
            raise VerificationError(f"ZIP 条目路径段不允许末尾空格：`{name}`")
        if len(part.encode("utf-8")) > MAX_SEGMENT_BYTES:
            raise VerificationError(f"ZIP 条目路径段超过 255 字节：`{name}`")


def validate_entry_name(name: Any) -> str:
    if not isinstance(name, str) or not name:
        raise VerificationError("plugin.toml 的 entry 必须是非空字符串")
    if name.startswith("/") or name.startswith("\\"):
        raise VerificationError(f"入口路径不允许绝对路径：`{name}`")
    if "/" in name or "\\" in name:
        raise VerificationError(
            f"入口必须是包根目录下的单个文件名（扁平或单层 <id>/ 结构）：`{name}`"
        )
    if ":" in name:
        raise VerificationError(f"入口文件名不允许包含冒号：`{name}`")
    if name in (".", ".."):
        raise VerificationError(f"入口文件名非法：`{name}`")
    if name.endswith(" "):
        raise VerificationError(f"入口文件名不允许末尾空格：`{name}`")
    if "\x00" in name or any(ord(char) < 32 for char in name):
        raise VerificationError("入口文件名包含非法控制字符")
    if len(name.encode("utf-8")) > MAX_SEGMENT_BYTES:
        raise VerificationError("入口文件名超过 255 字节")
    return name


def determine_prefix(
    file_names: list[str], dir_names: list[str], plugin_id: str
) -> str:
    """返回包根前缀：扁平包为 ""，单层 <id>/ 包为 "<id>/"。

    这里只定位包根；是否允许子目录由 ``validate_layout`` 按运行时档位决定。
    """
    if not plugin_id or "/" in plugin_id or plugin_id in (".", ".."):
        raise VerificationError(f"索引中的插件 id 不能用于包路径：`{plugin_id}`")

    if "plugin.toml" in file_names:
        return ""

    prefix = f"{plugin_id}/"
    if f"{prefix}plugin.toml" not in file_names:
        raise VerificationError(
            "包内缺少 `plugin.toml`（只支持扁平结构或单层 `<id>/` 目录结构）"
        )
    for name in file_names:
        if not name.startswith(prefix):
            raise VerificationError(
                f"单层包内的文件必须全部位于 `{prefix}` 下：`{name}`"
            )
    for name in dir_names:
        if name.rstrip("/") != plugin_id and not name.startswith(prefix):
            raise VerificationError(
                f"单层包只允许 `<id>/` 及其子目录条目：`{name}`"
            )
    return prefix


def validate_layout(
    prefix: str,
    file_names: list[str],
    dir_names: list[str],
    *,
    allow_nested: bool,
) -> None:
    """按档位约束包结构：WASM 档保持扁平，Sidecar 档允许 `bin/` 等子目录。"""
    if allow_nested:
        return
    if prefix == "":
        for name in file_names:
            if "/" in name:
                raise VerificationError(
                    f"WASM 插件包不允许子目录：`{name}`（只允许根目录直接放文件）"
                )
        if dir_names:
            raise VerificationError(
                f"WASM 插件包不允许目录条目：`{dir_names[0]}`"
            )
        return
    for name in file_names:
        remainder = name[len(prefix):]
        if "/" in remainder:
            raise VerificationError(
                f"WASM 插件包不允许更深的子目录：`{name}`"
            )
    for name in dir_names:
        if name.rstrip("/") != prefix.rstrip("/"):
            raise VerificationError(
                f"WASM 插件包不允许更深的子目录条目：`{name}`"
            )


def read_entry_chunks(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    manifest_name: str,
    max_bytes: int,
):
    """流式读取一个条目，返回 (实际字节数, 前 4 字节, 清单字节)。"""
    actual = 0
    first_four = b""
    manifest_buffer: bytearray | None = bytearray() if info.filename == manifest_name else None

    try:
        with archive.open(info) as handle:
            while True:
                chunk = handle.read(CHUNK_SIZE)
                if not chunk:
                    break
                actual += len(chunk)
                if actual > max_bytes:
                    raise VerificationError(
                        f"解压实际读取总字节超过上限 {MAX_UNCOMPRESSED_BYTES}"
                    )
                if len(first_four) < 4:
                    first_four += chunk[: 4 - len(first_four)]
                if manifest_buffer is not None:
                    manifest_buffer.extend(chunk)
                    if len(manifest_buffer) > MAX_MANIFEST_BYTES:
                        raise VerificationError(
                            f"`plugin.toml` 超过 {MAX_MANIFEST_BYTES} 字节上限"
                        )
    except VerificationError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        RuntimeError,
        NotImplementedError,
        ValueError,
        OSError,
        EOFError,
        zlib.error,
    ) as exc:
        raise VerificationError(
            f"读取 ZIP 条目 `{info.filename}` 失败：{exc}"
        ) from exc

    return actual, first_four, bytes(manifest_buffer) if manifest_buffer is not None else None


def inspect_package(
    path: Path,
    entry: dict[str, Any],
    index_permissions: dict[str, Any] | None = None,
    *,
    check_permissions: bool = True,
    check_runtime_tier: bool = True,
) -> PackageFacts:
    """执行 ZIP 安全闸门、清单一致性与入口检查。

    WASM 档按原规则校验 `.wasm` 入口魔数；Sidecar 档改为校验
    ``sidecar_entries`` 声明的原生二进制，不要求 ``plugin.wasm``。

    ``check_permissions=False`` 时只解析 ``plugin.toml`` 的权限并原样返回，
    不做「索引 vs 清单」比对；Release 自动同步用它先拿到新包真实权限，再
    由同步脚本做新旧权限 diff。``check_runtime_tier=False`` 同理用于同步
    机器人：先取包内真实档位，再与索引条目比较。
    """
    plugin_id = entry.get("id")
    if not isinstance(plugin_id, str) or not plugin_id:
        raise VerificationError("索引条目缺少合法的 id")

    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError) as exc:
        raise VerificationError(f"安装包不是合法的 ZIP：{exc}") from exc

    with archive:
        infos = archive.infolist()
        if not infos:
            raise VerificationError("ZIP 是空包")
        if len(infos) > MAX_ZIP_ENTRIES:
            raise VerificationError(
                f"ZIP 条目数 {len(infos)} 超过上限 {MAX_ZIP_ENTRIES}"
            )

        seen: set[str] = set()
        for info in infos:
            validate_zip_path(info.filename)
            if info.filename in seen:
                raise VerificationError(f"ZIP 存在重复路径：`{info.filename}`")
            seen.add(info.filename)

            mode = info.external_attr >> 16
            file_type = stat.S_IFMT(mode)
            if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise VerificationError(
                    f"ZIP 条目 `{info.filename}` 是符号链接或设备文件，已拒绝"
                )

        file_names = [info.filename for info in infos if not info.is_dir()]
        dir_names = [info.filename for info in infos if info.is_dir()]
        prefix = determine_prefix(file_names, dir_names, plugin_id)
        manifest_name = f"{prefix}plugin.toml"

        if manifest_name not in file_names:
            raise VerificationError("包内缺少 `plugin.toml`")
        if any(name.rsplit("/", 1)[-1] == "settings.json" for name in file_names):
            raise VerificationError("插件包禁止夹带 `settings.json`")

        declared_total = sum(info.file_size for info in infos)
        if declared_total > MAX_UNCOMPRESSED_BYTES:
            raise VerificationError(
                f"ZIP 头部声明的解压总大小 {declared_total} 字节"
                f"超过上限 {MAX_UNCOMPRESSED_BYTES} 字节"
            )

        info_by_name = {info.filename: info for info in infos}
        manifest_info = info_by_name[manifest_name]
        if manifest_info.file_size > MAX_MANIFEST_BYTES:
            raise VerificationError(
                f"`plugin.toml` 声明大小 {manifest_info.file_size} 字节"
                f"超过上限 {MAX_MANIFEST_BYTES} 字节"
            )

        actual_total = 0
        first_four: dict[str, bytes] = {}
        manifest_bytes: bytes | None = None

        for info in infos:
            if info.is_dir():
                if info.file_size != 0:
                    raise VerificationError(
                        f"ZIP 目录条目 `{info.filename}` 声明了非零大小"
                    )
                continue
            if info.flag_bits & 0x1:
                raise VerificationError(f"ZIP 条目 `{info.filename}` 被加密，已拒绝")

            actual, first, manifest = read_entry_chunks(
                archive,
                info,
                manifest_name,
                MAX_UNCOMPRESSED_BYTES - actual_total,
            )
            if actual != info.file_size:
                raise VerificationError(
                    f"ZIP 条目 `{info.filename}` 头部声明 {info.file_size} 字节，"
                    f"实际读取 {actual} 字节（疑似 Zip-Bomb 或被篡改）"
                )
            actual_total += actual
            if actual_total > MAX_UNCOMPRESSED_BYTES:
                raise VerificationError(
                    f"解压实际读取总字节超过上限 {MAX_UNCOMPRESSED_BYTES}"
                )
            first_four[info.filename] = first
            if manifest is not None:
                manifest_bytes = manifest

        if manifest_bytes is None:
            raise VerificationError("未能读取 `plugin.toml`")
        if tomllib is None:
            raise VerificationError("验包脚本需要 Python 3.11+（tomllib）")

        try:
            manifest_text = manifest_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VerificationError(f"`plugin.toml` 必须是 UTF-8 文本：{exc}") from exc
        try:
            manifest = tomllib.loads(manifest_text)
        except tomllib.TOMLDecodeError as exc:
            raise VerificationError(f"`plugin.toml` 解析失败：{exc}") from exc
        if not isinstance(manifest, dict):
            raise VerificationError("`plugin.toml` 顶层必须是表（table）")

        manifest_id = manifest.get("id")
        if manifest_id != plugin_id:
            raise VerificationError(
                f"manifest.id 与索引不一致：plugin.toml=`{manifest_id}`，"
                f"index.json=`{plugin_id}`"
            )

        manifest_version = manifest.get("version", "0.1.0")
        entry_version = entry.get("version")
        if manifest_version != entry_version:
            raise VerificationError(
                f"manifest.version 与索引不一致：plugin.toml=`{manifest_version}`，"
                f"index.json=`{entry_version}`"
            )

        runtime_tier = normalize_runtime_tier(
            manifest.get("runtime_tier", "wasm"), "plugin.toml"
        )
        sidecar_entries = normalize_sidecar_entries(
            manifest.get("sidecar_entries", {}), "plugin.toml"
        )
        validate_layout(
            prefix,
            file_names,
            dir_names,
            allow_nested=runtime_tier == "sidecar",
        )

        if check_runtime_tier:
            index_tier = normalize_runtime_tier(
                entry.get("runtime_tier", "wasm"), "index.json"
            )
            if index_tier != runtime_tier:
                raise VerificationError(
                    "运行时档位不一致（防止索引把原生进程伪装成 WASM）："
                    f"plugin.toml=`{runtime_tier}` / index.json=`{index_tier}`；"
                    "sidecar 插件必须在索引显式声明 runtime_tier = \"sidecar\""
                )
            declared_sidecars = normalize_sidecar_entries(
                entry.get("sidecar_entries"), "index.json"
            )
            if declared_sidecars != sidecar_entries:
                raise VerificationError(
                    "sidecar_entries 声明不一致（防止索引隐藏原生二进制）："
                    f"plugin.toml={json.dumps(sidecar_entries, ensure_ascii=False)} / "
                    f"index.json={json.dumps(declared_sidecars, ensure_ascii=False)}"
                )

        def check_package_file(full_name: str, label: str) -> None:
            info = info_by_name.get(full_name)
            if info is None or info.is_dir():
                raise VerificationError(f"{label} `{full_name}` 不存在")
            if info.file_size == 0:
                raise VerificationError(f"{label} `{full_name}` 是空文件")
            if info.file_size > MAX_ENTRY_BYTES:
                raise VerificationError(
                    f"{label} `{full_name}` 超过 {MAX_ENTRY_BYTES} 字节上限"
                )

        manifest_entry = manifest.get("entry", DEFAULT_ENTRY)
        if runtime_tier == "sidecar":
            # 宿主的入口选择：先命中当前平台的 <os>-<arch> 键，未命中回退 manifest.entry。
            # 因此 entry 是真实的启动路径，必须始终校验，不能只信 sidecar_entries。
            if not isinstance(manifest_entry, str) or not is_safe_relative_path(
                manifest_entry
            ):
                raise VerificationError(
                    f"sidecar 入口路径非法：`{manifest_entry}`（必须是包内安全相对路径）"
                )
            check_package_file(f"{prefix}{manifest_entry}", "sidecar 回退入口文件")
            if not sidecar_entries:
                raise VerificationError(
                    "sidecar 插件必须在 plugin.toml 与 index.json 声明非空的 "
                    "sidecar_entries（宿主会回退启动 entry，它必须经过索引声明与审批）"
                )
            if manifest_entry not in set(sidecar_entries.values()):
                raise VerificationError(
                    "sidecar 的 entry 未列入 sidecar_entries（宿主在无平台键时会启动它，"
                    f"却从未经过索引声明与审批）：`{manifest_entry}`"
                )
            for key, relative in sidecar_entries.items():
                check_package_file(
                    f"{prefix}{relative}",
                    f"sidecar_entries.{key} 声明的入口文件",
                )
            entry_name = manifest_entry
        else:
            entry_name = validate_entry_name(manifest_entry)
            entry_path = f"{prefix}{entry_name}"
            check_package_file(entry_path, "入口文件")
            magic = first_four.get(entry_path, b"")
            if len(magic) < 4 or magic != b"\x00asm":
                raise VerificationError(
                    f"入口文件 `{entry_path}` 前 4 字节不是 WASM 魔数 `\\x00asm`"
                )
        manifest_permissions = normalize_permissions(
            manifest.get("permissions", {}), "plugin.toml"
        )
        if check_permissions:
            if index_permissions is None:
                index_permissions = normalize_permissions(
                    entry.get("permissions", {}), "index.json"
                )
            compare_permissions(index_permissions, manifest_permissions)
        else:
            index_permissions = manifest_permissions

        return PackageFacts(
            permissions=index_permissions,
            manifest_permissions=manifest_permissions,
            entry_name=entry_name,
            file_count=len(file_names),
            declared_bytes=declared_total,
            actual_bytes=actual_total,
            runtime_tier=runtime_tier,
            sidecar_entries=sidecar_entries,
        )


def audit_entry(
    entry: dict[str, Any],
    base_entry: dict[str, Any] | None,
    *,
    mode: str,
    allow_local_url: bool,
) -> EntryAudit:
    """审查单个条目；所有失败都收敛到 EntryAudit.errors。"""
    entry_id = str(entry.get("id", "<unknown>")) if isinstance(entry, dict) else "<unknown>"
    version = str(entry.get("version", "")) if isinstance(entry, dict) else ""
    base_version = (
        str(base_entry.get("version"))
        if isinstance(base_entry, dict) and "version" in base_entry
        else None
    )
    audit = EntryAudit(
        entry_id=entry_id,
        version=version,
        base_version=base_version,
        mode=mode,
    )

    if not isinstance(entry, dict):
        audit.errors.append("条目不是 JSON 对象")
        return audit

    try:
        audit.permissions = normalize_permissions(
            entry.get("permissions", {}), "index.json"
        )
    except VerificationError as exc:
        audit.errors.append(str(exc))
        return audit

    try:
        parse_semver(str(entry.get("version", "")))
    except VerificationError as exc:
        audit.errors.append(str(exc))
        return audit

    try:
        check_version_rules(entry, base_entry, mode)
    except VerificationError as exc:
        audit.errors.append(str(exc))
        return audit

    package_path: Path | None = None
    try:
        url, expected_sha256 = require_download_fields(entry)
        audit.expected_sha256 = expected_sha256
        package_path, package_size = download_package(url, allow_local_url)
        audit.package_size = package_size

        actual_sha256 = sha256_file(package_path)
        audit.actual_sha256 = actual_sha256
        audit.sha256_ok = expected_sha256.lower() == actual_sha256.lower()
        if not audit.sha256_ok:
            raise VerificationError(
                "SHA-256 不匹配："
                f"index.json 期望 `{expected_sha256}`，"
                f"实际下载为 `{actual_sha256}`"
            )

        facts = inspect_package(package_path, entry, audit.permissions)
        audit.permissions = facts.permissions
        audit.manifest_permissions = facts.manifest_permissions
        audit.runtime_tier = facts.runtime_tier
    except PermissionMismatch as exc:
        audit.manifest_permissions = exc.manifest_permissions
        audit.errors.append(str(exc))
    except VerificationError as exc:
        audit.errors.append(str(exc))
    except Exception as exc:  # 兜底：保证报告仍能生成
        traceback.print_exc()
        audit.errors.append(f"审查脚本内部错误：{exc}")
    finally:
        if package_path is not None:
            try:
                package_path.unlink(missing_ok=True)
            except OSError:
                pass

    return audit


def format_bytes(size: int | None) -> str:
    if size is None:
        return "—"
    if size < 1024:
        return f"{size} 字节"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB（{size} 字节）"
    return f"{size / (1024 * 1024):.2f} MiB（{size} 字节）"


def format_permissions(permissions: dict[str, Any]) -> str:
    if not permissions:
        return "—"
    parts: list[str] = []
    for key in PERMISSION_ORDER:
        default: Any = False if key in PERMISSION_BOOL_KEYS else []
        value = permissions.get(key, default)
        rendered = json.dumps(value, ensure_ascii=False)
        if key in HIGH_RISK_KEYS and value:
            parts.append(f"**{key}={rendered}** ⚠️")
        else:
            parts.append(f"{key}={rendered}")
    return ", ".join(parts)


def high_risk_permissions(permissions: dict[str, Any]) -> list[str]:
    findings: list[str] = []
    if permissions.get("fs_write"):
        findings.append("fs_write=true")
    if permissions.get("process_exec"):
        findings.append("process_exec=true")
    for key in ("pty", "background_daemon", "local_server", "os_automation"):
        if permissions.get(key):
            findings.append(f"{key}=true")
    domains = permissions.get("http_domains")
    if isinstance(domains, list) and domains:
        findings.append(
            f"http_domains={json.dumps(domains, ensure_ascii=False)}"
        )
    return findings


def md_cell(value: Any) -> str:
    return (
        html.escape(str(value), quote=False)
        .replace("|", "\\|")
        .replace("\n", " ")
    )


def md_text(value: Any) -> str:
    return html.escape(str(value), quote=False).replace("\n", "<br>")


def render_report(
    *,
    mode: str,
    base_ref: str | None,
    audits: list[EntryAudit],
    global_errors: list[str],
    index_label: str,
    allow_local_url: bool,
) -> str:
    """生成中文 Markdown 审查报告。"""
    total = len(audits)
    failed = sum(1 for audit in audits if not audit.success)
    passed = total - failed
    ok = not global_errors and failed == 0
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    lines: list[str] = ["# Melody Alpha 插件包审查报告", ""]
    mode_text = (
        "全量巡检"
        if mode == "all"
        else f"PR 变更审查（base: `{base_ref or 'unknown'}`）"
    )
    lines.append(f"- 模式：{mode_text}")
    lines.append(f"- 索引：`{index_label}`")
    lines.append(f"- 时间：{timestamp}")
    if allow_local_url:
        lines.append("- 本地 URL 放行：已开启（仅用于本地测试）")
    lines.append(
        f"- 结果：{'✅ 通过' if ok else '❌ 失败'}"
        f"（{total} 个插件，{passed} 通过 / {failed} 失败）"
    )
    lines.append("")

    if global_errors:
        lines.append("## 全局错误")
        lines.append("")
        for error in global_errors:
            lines.append(f"- ❌ {md_text(error)}")
        lines.append("")

    if not audits:
        if not global_errors:
            if mode == "all":
                lines.append("当前索引没有插件条目，无需下载验包。")
            else:
                lines.append("本次 PR 没有新增或修改的插件条目，无需下载验包。")
            lines.append("")
    else:
        lines.append("## 审查结果")
        lines.append("")
        lines.append("| 插件 | 版本 | 档位 | 包体积 | SHA-256 | 权限 | 结果 |")
        lines.append("| --- | --- | --- | ---: | --- | --- | --- |")
        for audit in audits:
            if audit.sha256_ok is True:
                sha_text = "✅ 匹配"
            elif audit.sha256_ok is False:
                sha_text = "❌ 不匹配"
            else:
                sha_text = "—"
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{md_cell(audit.entry_id)}`",
                        md_cell(audit.version_note),
                        "sidecar ⚠️" if audit.runtime_tier == "sidecar" else "wasm",
                        md_cell(format_bytes(audit.package_size)),
                        sha_text,
                        md_cell(format_permissions(audit.permissions)),
                        "✅ 通过" if audit.success else "❌ 失败",
                    ]
                )
                + " |"
            )
        lines.append("")

        failures = [audit for audit in audits if audit.errors]
        if failures:
            lines.append("## 失败原因")
            lines.append("")
            for audit in failures:
                lines.append(f"- ❌ `{md_cell(audit.entry_id)}`")
                for error in audit.errors:
                    lines.append(f"  - {md_text(error)}")
            lines.append("")

        risky: list[tuple[EntryAudit, list[str]]] = []
        for audit in audits:
            index_findings = high_risk_permissions(audit.permissions)
            findings = list(index_findings)
            for item in high_risk_permissions(audit.manifest_permissions):
                if item in index_findings:
                    continue
                label = f"{item}（plugin.toml）"
                if label not in findings:
                    findings.append(label)
            if audit.runtime_tier == "sidecar":
                findings.insert(
                    0, "runtime_tier=sidecar（原生可信进程，不受 WASM 沙箱限制）"
                )
            if findings:
                risky.append((audit, findings))
        if risky:
            lines.append("## 高危权限")
            lines.append("")
            for audit, findings in risky:
                lines.append(
                    f"- ⚠️ `{md_cell(audit.entry_id)}`："
                    + "；".join(md_text(item) for item in findings)
                )
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_report(path: Path, report: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(report, encoding="utf-8")
    except OSError as exc:
        raise VerificationError(f"写入审查报告失败：{path}：{exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="下载并深度审查 Melody Alpha 插件市场安装包。"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--base",
        metavar="GIT_REF",
        help="PR 模式：对比 <GIT_REF>:index.json，只审查新增或修改的条目",
    )
    mode.add_argument(
        "--all",
        action="store_true",
        help="全量巡检：审查当前 index.json 中的全部条目",
    )
    parser.add_argument(
        "--report-file",
        metavar="PATH",
        help="Markdown 审查报告输出路径；不指定时打印到 stdout",
    )
    parser.add_argument(
        "--allow-local-url",
        action="store_true",
        help="本地测试用：放行 file:// 与 http://127.0.0.1 的下载地址",
    )
    parser.add_argument(
        "--index",
        default=str(DEFAULT_INDEX),
        help="索引文件路径（默认仓库根目录 index.json）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    args = build_parser().parse_args(argv)
    mode = "all" if args.all else "pr"
    index_path = Path(args.index)
    report_path = Path(args.report_file) if args.report_file else None

    global_errors: list[str] = []
    audits: list[EntryAudit] = []

    try:
        current_plugins = load_index_file(index_path)
        if mode == "pr":
            if current_plugins:
                git_root = index_path.resolve().parent
                if not (git_root / ".git").exists():
                    git_root = ROOT
                base_plugins = load_base_index(args.base, git_root)
                selected = select_entries(current_plugins, base_plugins, mode)
            else:
                selected = []
        else:
            selected = select_entries(current_plugins, None, mode)

        print(f"审查模式：{'全量巡检' if mode == 'all' else f'PR 变更（base={args.base}）'}")
        print(f"待审查插件：{len(selected)} 个")

        for entry, base_entry in selected:
            plugin_id = str(entry.get("id", "<unknown>"))
            version = str(entry.get("version", ""))
            print(f"  - {plugin_id} {version} …", end="", flush=True)
            audit = audit_entry(
                entry,
                base_entry,
                mode=mode,
                allow_local_url=args.allow_local_url,
            )
            audits.append(audit)
            print(" ✅" if audit.success else " ❌")
            for error in audit.errors:
                print(f"      {error}")
    except VerificationError as exc:
        global_errors.append(str(exc))
    except Exception as exc:  # 兜底：仍然写报告
        traceback.print_exc()
        global_errors.append(f"审查脚本内部错误：{exc}")

    report = render_report(
        mode=mode,
        base_ref=args.base,
        audits=audits,
        global_errors=global_errors,
        index_label=str(index_path),
        allow_local_url=args.allow_local_url,
    )

    if report_path is not None:
        try:
            write_report(report_path, report)
            print(f"审查报告：{report_path}")
        except VerificationError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            print(report)
            return 1
    else:
        print()
        print(report, end="")

    failed = sum(1 for audit in audits if not audit.success)
    if global_errors:
        for error in global_errors:
            print(f"❌ {error}", file=sys.stderr)
    print(
        f"审查完成：共 {len(audits)} 个插件，"
        f"通过 {len(audits) - failed} 个，失败 {failed} 个。"
    )
    return 0 if not global_errors and failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
