#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验 Melody Alpha 插件市场索引（index.json）与单条目模板。

只依赖 Python 3 标准库，本地与 GitHub Actions 共用。

用法：
    python3 scripts/validate_index.py
    python3 scripts/validate_index.py index.json templates/entry.example.json

校验失败时以非零码退出，并输出中文错误。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX = ROOT / "index.json"
DEFAULT_TEMPLATE = ROOT / "templates" / "entry.example.json"
DEFAULT_SCHEMA = ROOT / "schema" / "index.schema.json"

SCHEMA_VERSION = 1
MAX_ID_LEN = 64
MIN_ID_LEN = 3
MAX_NAME_LEN = 128
MAX_AUTHOR_LEN = 64
MAX_DESCRIPTION_LEN = 200
MAX_TAGS = 32
MAX_TAG_LEN = 32
MAX_URL_LEN = 2048
MAX_DOMAIN_LEN = 253
MAX_PERMISSION_ITEMS = 64
MAX_VERSION_LEN = 64
MAX_METHOD_LEN = 128
MAX_SIDECAR_ENTRIES = 16
MAX_SIDECAR_KEY_LEN = 64
MAX_ENTRY_PATH_LEN = 512
MAX_PATH_SEGMENT_BYTES = 255

CATEGORIES = ("knowledge", "productivity", "assistant", "developer")
RUNTIME_TIERS = ("wasm", "sidecar")

TOP_LEVEL_KEYS = {"schema_version", "updated_at", "plugins"}
ENTRY_KEYS = {
    "id",
    "name",
    "version",
    "author",
    "description",
    "icon",
    "icon_url",
    "category",
    "tags",
    "permissions",
    "runtime_tier",
    "sidecar_entries",
    "homepage",
    "readme_url",
    "download_url",
    "sha256",
    "min_host_version",
}
ENTRY_REQUIRED = (
    "id",
    "name",
    "version",
    "author",
    "description",
    "icon",
    "category",
)
PERMISSION_KEYS = {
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
}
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

ID_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*[a-z0-9]$")
SIDECAR_KEY_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$")
SIDECAR_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
ICON_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UPDATED_AT_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|\+00:00)$"
)
DOMAIN_RE = re.compile(
    r"^(?:\*\.)?[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
    r"(?::[0-9]{1,5})?$"
)
SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)
LOOSE_SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)


class DuplicateKeyError(ValueError):
    """JSON 对象内出现重复键。"""


class Report:
    """收集错误与警告，最后统一输出。"""

    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, where: str, message: str) -> None:
        self.errors.append(f"{where}：{message}")

    def warn(self, where: str, message: str) -> None:
        self.warnings.append(f"{where}：{message}")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError(f"对象内存在重复键 `{key}`")
        result[key] = value
    return result


def load_json(path: Path, label: str, report: Report) -> Any | None:
    """读取并解析 JSON；失败时记录错误并返回 None。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        report.error(label, "文件不存在")
        return None
    except OSError as exc:
        report.error(label, f"读取失败：{exc}")
        return None
    try:
        return json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except DuplicateKeyError as exc:
        report.error(label, f"JSON 解析失败：{exc}")
        return None
    except json.JSONDecodeError as exc:
        report.error(
            label,
            f"JSON 解析失败：第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}",
        )
        return None


def check_unknown_keys(
    obj: dict[str, Any], allowed: set[str], where: str, report: Report
) -> None:
    for key in obj:
        if key not in allowed:
            report.error(
                where,
                f"不允许的字段 `{key}`（字段说明见 schema/index.schema.json）",
            )


def check_string(
    value: Any,
    field: str,
    where: str,
    report: Report,
    *,
    max_length: int,
    min_length: int = 1,
    allow_empty: bool = False,
    allow_newline: bool = False,
) -> bool:
    if not isinstance(value, str):
        report.error(where, f"`{field}` 必须是字符串")
        return False
    if value == "" and allow_empty:
        return True
    if len(value) < min_length or not value.strip():
        report.error(where, f"`{field}` 不能为空")
        return False
    if len(value) > max_length:
        report.error(
            where, f"`{field}` 长度不能超过 {max_length}（当前 {len(value)}）"
        )
        return False
    if not allow_newline and ("\n" in value or "\r" in value):
        report.error(where, f"`{field}` 不能包含换行")
        return False
    return True


def is_valid_market_id(value: str) -> bool:
    """市场 id：3–64 位小写字母/数字/./-，首尾为字母或数字，且不含 `..`。"""
    return (
        MIN_ID_LEN <= len(value) <= MAX_ID_LEN
        and ID_RE.fullmatch(value) is not None
        and ".." not in value
    )


def check_id(value: Any, where: str, report: Report) -> None:
    if not isinstance(value, str):
        report.error(where, "`id` 必须是字符串")
        return
    if not MIN_ID_LEN <= len(value) <= MAX_ID_LEN:
        report.error(
            where, f"`id` 长度必须在 {MIN_ID_LEN}–{MAX_ID_LEN} 之间（当前 {len(value)}）"
        )
        return
    if ID_RE.fullmatch(value) is None:
        report.error(
            where,
            "`id` 只能由小写字母、数字、`.` 和 `-` 组成，且必须以字母或数字开头/结尾",
        )
        return
    if ".." in value:
        report.error(where, "`id` 不能包含连续的 `..`")


def check_semver(value: Any, field: str, where: str, report: Report, *, loose: bool = False) -> None:
    if not isinstance(value, str):
        report.error(where, f"`{field}` 必须是字符串")
        return
    if not 1 <= len(value) <= MAX_VERSION_LEN:
        report.error(
            where, f"`{field}` 长度必须在 1–{MAX_VERSION_LEN} 之间"
        )
        return
    pattern = LOOSE_SEMVER_RE if loose else SEMVER_RE
    if pattern.fullmatch(value) is None:
        example = "0.1 / 0.1.0" if loose else "0.1.0"
        report.error(where, f"`{field}` 必须是语义化版本号，如 {example}")


def check_https_url(
    value: Any,
    field: str,
    where: str,
    report: Report,
    *,
    require_zip: bool = False,
) -> None:
    if not isinstance(value, str):
        report.error(where, f"`{field}` 必须是字符串")
        return
    if value == "":
        return
    if len(value) > MAX_URL_LEN:
        report.error(where, f"`{field}` 长度不能超过 {MAX_URL_LEN}")
        return
    if any(char.isspace() for char in value) or "\\" in value:
        report.error(where, f"`{field}` 不能包含空白或反斜杠")
        return
    parts = urlsplit(value)
    if parts.scheme != "https":
        report.error(where, f"`{field}` 必须以 https:// 开头")
        return
    if not parts.netloc:
        report.error(where, f"`{field}` 缺少域名")
        return
    if require_zip and not parts.path.endswith(".zip"):
        report.error(where, f"`{field}` 非空时必须指向 `.zip` 安装包")


def check_marketplace_url(
    value: Any, field: str, where: str, report: Report
) -> None:
    """校验 icon_url / readme_url，与宿主 validate_marketplace_url 对齐。

    允许：空字符串、https://、本机回环 http://（127.0.0.1 / localhost）、
    file:// 绝对路径。其余协议与相对路径一律拒绝。
    """
    if not isinstance(value, str):
        report.error(where, f"`{field}` 必须是字符串")
        return
    if value == "":
        return
    if len(value) > MAX_URL_LEN:
        report.error(where, f"`{field}` 长度不能超过 {MAX_URL_LEN}")
        return
    if any(char.isspace() for char in value) or "\\" in value:
        report.error(where, f"`{field}` 不能包含空白或反斜杠")
        return
    try:
        parts = urlsplit(value)
    except ValueError:
        report.error(where, f"`{field}` 不是合法 URL")
        return
    scheme = parts.scheme.lower()
    if scheme == "https":
        if not parts.netloc:
            report.error(where, f"`{field}` 缺少域名")
        return
    if scheme == "http":
        if parts.hostname in ("127.0.0.1", "localhost"):
            return
        report.error(
            where,
            f"`{field}` 只允许 https:// 或本机回环 http://127.0.0.1 / http://localhost",
        )
        return
    if scheme == "file":
        if parts.netloc != "" or not parts.path.startswith("/"):
            report.error(where, f"`{field}` 的 file:// 只允许绝对路径")
        return
    report.error(
        where,
        f"`{field}` 只允许 https://、本机回环 http:// 或 file:// 绝对路径",
    )


def is_valid_sidecar_key(key: str) -> bool:
    """旁路进程逻辑名：1–64 位 `[a-z0-9_-]`，首尾不能是 `-` / `_`。"""
    return (
        1 <= len(key) <= MAX_SIDECAR_KEY_LEN
        and SIDECAR_KEY_RE.fullmatch(key) is not None
    )


def is_safe_relative_path(value: str) -> bool:
    """包内安全相对路径：无绝对路径、反斜杠、冒号、控制字符与 `.` / `..` 段。"""
    if not value or len(value) > MAX_ENTRY_PATH_LEN:
        return False
    if value.startswith("/") or "\\" in value or ":" in value:
        return False
    if any(ord(char) < 32 for char in value):
        return False
    if SIDECAR_PATH_RE.fullmatch(value) is None:
        return False
    for part in value.split("/"):
        if part in (".", ".."):
            return False
        if len(part.encode("utf-8")) > MAX_PATH_SEGMENT_BYTES:
            return False
    return True


def check_sidecar_entries(value: Any, where: str, report: Report) -> None:
    if not isinstance(value, dict):
        report.error(where, "`sidecar_entries` 必须是 JSON 对象（逻辑名 → 包内相对路径）")
        return
    if len(value) > MAX_SIDECAR_ENTRIES:
        report.error(
            where,
            f"`sidecar_entries` 最多 {MAX_SIDECAR_ENTRIES} 项（当前 {len(value)}）",
        )
    for key, path in value.items():
        item_where = f"{where}.{key}"
        if not is_valid_sidecar_key(key):
            report.error(
                item_where,
                f"旁路进程逻辑名非法：`{key}`（只允许小写字母/数字/`-`/`_`，"
                f"长度 1–{MAX_SIDECAR_KEY_LEN}，首尾不能是 `-` / `_`）",
            )
        if not isinstance(path, str):
            report.error(item_where, "旁路进程路径必须是字符串")
        elif not is_safe_relative_path(path):
            report.error(
                item_where,
                f"旁路进程路径非法：`{path}`（必须是包内安全相对路径，"
                "不允许绝对路径、反斜杠、冒号或 `..` 穿越）",
            )


def is_valid_method_name(method: str) -> bool:
    """能力方法名：`<段>(.<段>)*`，段内只允许小写字母、数字、`_`、`-`。"""
    if not method or len(method) > MAX_METHOD_LEN:
        return False
    for segment in method.split("."):
        if not 1 <= len(segment) <= 64:
            return False
        if segment.startswith("-") or segment.endswith("-"):
            return False
        for char in segment:
            if not (
                "a" <= char <= "z"
                or "0" <= char <= "9"
                or char in "_-"
            ):
                return False
    return True


def is_valid_bus_rule(rule: str) -> bool:
    """能力总线白名单：*、<id>、<id>::<method> 或 <id>::*。"""
    if rule == "*":
        return True
    if "::" in rule:
        plugin_id, _, method = rule.partition("::")
        return is_valid_market_id(plugin_id) and (
            method == "*" or is_valid_method_name(method)
        )
    return is_valid_market_id(rule)


def check_permissions(value: Any, where: str, report: Report) -> None:
    if not isinstance(value, dict):
        report.error(where, "`permissions` 必须是 JSON 对象")
        return
    check_unknown_keys(value, PERMISSION_KEYS, where, report)

    for key in PERMISSION_BOOL_KEYS:
        if key in value and type(value[key]) is not bool:
            report.error(f"{where}.{key}", "必须是布尔值 true / false")

    for key in PERMISSION_LIST_KEYS:
        if key not in value:
            continue
        items = value[key]
        if not isinstance(items, list):
            report.error(f"{where}.{key}", "必须是字符串数组")
            continue
        if len(items) > MAX_PERMISSION_ITEMS:
            report.error(
                f"{where}.{key}",
                f"最多 {MAX_PERMISSION_ITEMS} 项（当前 {len(items)}）",
            )
        seen: set[str] = set()
        for index, item in enumerate(items):
            item_where = f"{where}.{key}[{index}]"
            if not isinstance(item, str):
                report.error(item_where, "必须是字符串")
                continue
            if item in seen:
                report.error(item_where, f"重复项 `{item}`")
            seen.add(item)
            if key == "http_domains":
                if not is_valid_http_domain(item):
                    report.error(
                        item_where,
                        f"HTTP 域名非法：`{item}`（只允许裸域名、`*.` 前缀与可选端口）",
                    )
            else:
                if not is_valid_bus_rule(item):
                    report.error(
                        item_where,
                        f"bus_invoke 条目非法：`{item}`（如 melody.notes、melody.notes::notes.search、melody.notes::*、*）",
                    )


def is_valid_http_domain(domain: str) -> bool:
    """与宿主 is_valid_http_domain 保持一致。"""
    if not domain or len(domain) > MAX_DOMAIN_LEN:
        return False
    if any(char.isspace() for char in domain):
        return False
    if "://" in domain or "/" in domain or "\\" in domain:
        return False
    host = domain[2:] if domain.startswith("*.") else domain
    if not host or host.startswith(".") or host.endswith("."):
        return False
    if ":" in host:
        host, _, port = host.partition(":")
        if not port or len(port) > 5 or not port.isdigit():
            return False
    if not host:
        return False
    if DOMAIN_RE.fullmatch(domain) is None:
        return False
    for label in host.split("."):
        if not label or len(label) > 63:
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
        if not all(char.isascii() and (char.isalnum() or char == "-") for char in label):
            return False
    return True


def check_entry(entry: Any, where: str, report: Report) -> None:
    if not isinstance(entry, dict):
        report.error(where, "条目必须是 JSON 对象")
        return

    check_unknown_keys(entry, ENTRY_KEYS, where, report)

    for field in ENTRY_REQUIRED:
        if field not in entry:
            report.error(where, f"缺少必填字段 `{field}`")

    if "id" in entry:
        check_id(entry["id"], f"{where}.id", report)

    if "name" in entry:
        check_string(
            entry["name"], "name", f"{where}.name", report, max_length=MAX_NAME_LEN
        )

    if "version" in entry:
        check_semver(entry["version"], "version", f"{where}.version", report)

    if "author" in entry:
        check_string(
            entry["author"],
            "author",
            f"{where}.author",
            report,
            max_length=MAX_AUTHOR_LEN,
        )

    if "description" in entry:
        check_string(
            entry["description"],
            "description",
            f"{where}.description",
            report,
            max_length=MAX_DESCRIPTION_LEN,
        )

    if "icon" in entry:
        icon = entry["icon"]
        if not isinstance(icon, str):
            report.error(f"{where}.icon", "`icon` 必须是字符串")
        elif not 1 <= len(icon) <= 64 or ICON_RE.fullmatch(icon) is None:
            report.error(
                f"{where}.icon",
                "`icon` 只能由小写字母、数字和 `-` 组成，如 book-open / sparkles / puzzle",
            )

    if "category" in entry:
        category = entry["category"]
        if not isinstance(category, str) or category not in CATEGORIES:
            report.error(
                f"{where}.category",
                f"`category` 必须是四选一：{' | '.join(CATEGORIES)}",
            )

    if "tags" in entry:
        tags = entry["tags"]
        if not isinstance(tags, list):
            report.error(f"{where}.tags", "`tags` 必须是字符串数组")
        else:
            if len(tags) > MAX_TAGS:
                report.error(
                    f"{where}.tags", f"最多 {MAX_TAGS} 个标签（当前 {len(tags)}）"
                )
            seen_tags: set[str] = set()
            for index, tag in enumerate(tags):
                tag_where = f"{where}.tags[{index}]"
                if not isinstance(tag, str):
                    report.error(tag_where, "标签必须是字符串")
                    continue
                if not 1 <= len(tag) <= MAX_TAG_LEN or not tag.strip():
                    report.error(
                        tag_where, f"标签长度必须在 1–{MAX_TAG_LEN} 之间且不能为空白"
                    )
                    continue
                if tag in seen_tags:
                    report.error(tag_where, f"重复标签 `{tag}`")
                seen_tags.add(tag)

    if "permissions" in entry:
        check_permissions(entry["permissions"], f"{where}.permissions", report)

    if "runtime_tier" in entry:
        runtime_tier = entry["runtime_tier"]
        if not isinstance(runtime_tier, str) or runtime_tier not in RUNTIME_TIERS:
            report.error(
                f"{where}.runtime_tier",
                "`runtime_tier` 只能是 `wasm` 或 `sidecar`",
            )

    if "sidecar_entries" in entry:
        check_sidecar_entries(
            entry["sidecar_entries"], f"{where}.sidecar_entries", report
        )
        if entry["sidecar_entries"] and entry.get("runtime_tier", "wasm") == "wasm":
            report.error(
                f"{where}.sidecar_entries",
                "`sidecar_entries` 仅允许在 `runtime_tier` 为 `sidecar` 时声明",
            )

    if entry.get("runtime_tier") == "sidecar":
        # 宿主在平台键未命中时回退启动 manifest.entry；索引必须把每个可能启动的
        # 原生入口写进 sidecar_entries，否则提权审批会漏掉真实的启动路径。
        sidecar_entries = entry.get("sidecar_entries")
        if not isinstance(sidecar_entries, dict) or not sidecar_entries:
            report.error(
                f"{where}.sidecar_entries",
                "`runtime_tier` 为 `sidecar` 时必须声明非空的 `sidecar_entries`"
                "（宿主会在平台键未命中时回退启动 `entry`，它必须经过索引声明与审批）",
            )

    if "icon_url" in entry:
        check_marketplace_url(entry["icon_url"], "icon_url", f"{where}.icon_url", report)

    if "readme_url" in entry:
        check_marketplace_url(
            entry["readme_url"], "readme_url", f"{where}.readme_url", report
        )

    if "homepage" in entry:
        check_https_url(entry["homepage"], "homepage", f"{where}.homepage", report)

    if "download_url" in entry:
        check_https_url(
            entry["download_url"],
            "download_url",
            f"{where}.download_url",
            report,
            require_zip=True,
        )

    if "sha256" in entry:
        sha256 = entry["sha256"]
        if not isinstance(sha256, str):
            report.error(f"{where}.sha256", "`sha256` 必须是字符串")
        elif sha256 and SHA256_RE.fullmatch(sha256) is None:
            report.error(
                f"{where}.sha256",
                "`sha256` 必须是 64 位小写十六进制，如 9f2c...（不能包含大写或非十六进制字符）",
            )

    if "min_host_version" in entry:
        min_host_version = entry["min_host_version"]
        if not isinstance(min_host_version, str):
            report.error(f"{where}.min_host_version", "`min_host_version` 必须是字符串")
        elif min_host_version:
            check_semver(
                min_host_version,
                "min_host_version",
                f"{where}.min_host_version",
                report,
                loose=True,
            )

    download_url = entry.get("download_url")
    sha256 = entry.get("sha256")
    if isinstance(download_url, str) and download_url and not sha256:
        report.warn(
            where,
            "download_url 非空但未填写 sha256，宿主无法校验安装包完整性（强烈建议补充）",
        )
    if isinstance(sha256, str) and sha256 and not download_url:
        report.warn(where, "sha256 已填写但 download_url 为空，该条目暂不可下载")


def check_updated_at(value: Any, where: str, report: Report) -> None:
    if not isinstance(value, str):
        report.error(where, "`updated_at` 必须是 ISO-8601 UTC 时间字符串")
        return
    if UPDATED_AT_RE.fullmatch(value) is None:
        report.error(
            where,
            "`updated_at` 必须形如 2026-12-03T00:00:00Z，且使用 UTC（Z 或 +00:00）",
        )
        return
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        report.error(where, "`updated_at` 不是真实存在的日期时间")
        return
    if parsed.utcoffset() != timedelta(0):
        report.error(where, "`updated_at` 必须使用 UTC（Z 或 +00:00）")


def check_index(data: Any, label: str, report: Report) -> int:
    """校验整份索引，返回 plugins 条目数。"""
    if not isinstance(data, dict):
        report.error(label, "顶层必须是 JSON 对象")
        return 0

    check_unknown_keys(data, TOP_LEVEL_KEYS, label, report)

    for field in ("schema_version", "updated_at", "plugins"):
        if field not in data:
            report.error(label, f"缺少必填字段 `{field}`")

    if "schema_version" in data:
        version = data["schema_version"]
        if type(version) is not int:
            report.error(f"{label}.schema_version", "`schema_version` 必须是整数")
        elif version != SCHEMA_VERSION:
            report.error(
                f"{label}.schema_version",
                f"`schema_version` 必须为 {SCHEMA_VERSION}（当前 {version}）",
            )

    if "updated_at" in data:
        check_updated_at(data["updated_at"], f"{label}.updated_at", report)

    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        report.error(f"{label}.plugins", "`plugins` 必须是数组")
        return 0

    seen_ids: dict[str, int] = {}
    for index, entry in enumerate(plugins):
        entry_where = f"{label}.plugins[{index}]"
        check_entry(entry, entry_where, report)
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            plugin_id = entry["id"]
            if plugin_id in seen_ids:
                report.error(
                    f"{entry_where}.id",
                    f"id `{plugin_id}` 与 plugins[{seen_ids[plugin_id]}] 重复",
                )
            else:
                seen_ids[plugin_id] = index

    return len(plugins)


def check_schema_file(path: Path, report: Report) -> None:
    """确认 schema 文件本身可用（避免误改坏）。"""
    data = load_json(path, path.name, report)
    if data is None:
        return
    if not isinstance(data, dict):
        report.error(path.name, "JSON Schema 顶层必须是 JSON 对象")
        return
    if data.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
        report.error(
            path.name,
            "`$schema` 必须为 https://json-schema.org/draft/2020-12/schema",
        )
    defs = data.get("$defs")
    if not isinstance(defs, dict) or "entry" not in defs:
        report.error(path.name, "缺少 `$defs.entry`（单条目定义）")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(
        description="校验 Melody Alpha 插件市场索引（index.json）与单条目模板。"
    )
    parser.add_argument(
        "index",
        nargs="?",
        default=str(DEFAULT_INDEX),
        help="索引文件路径（默认 index.json）",
    )
    parser.add_argument(
        "template",
        nargs="?",
        default=str(DEFAULT_TEMPLATE),
        help="单条目模板路径（默认 templates/entry.example.json）",
    )
    parser.add_argument(
        "--schema",
        default=str(DEFAULT_SCHEMA),
        help="JSON Schema 路径（默认 schema/index.schema.json）",
    )
    args = parser.parse_args(argv)

    report = Report()
    index_path = Path(args.index)
    template_path = Path(args.template)

    index_data = load_json(index_path, index_path.name, report)
    plugin_count = 0
    if index_data is not None:
        plugin_count = check_index(index_data, index_path.name, report)

    template_data = load_json(template_path, template_path.name, report)
    if template_data is not None:
        check_entry(template_data, template_path.name, report)

    schema_path = Path(args.schema)
    if schema_path.exists():
        check_schema_file(schema_path, report)
    else:
        report.warn(schema_path.name, "未找到 JSON Schema，跳过 schema 自检")

    for warning in report.warnings:
        print(f"⚠️  {warning}", file=sys.stderr)

    if report.errors:
        for error in report.errors:
            print(f"❌ {error}", file=sys.stderr)
        print(f"\n校验失败：共 {len(report.errors)} 个错误。", file=sys.stderr)
        return 1

    print(
        f"✅ 校验通过：{index_path.name}（{plugin_count} 个插件）"
        f" · {template_path.name}（单条目模板）"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
