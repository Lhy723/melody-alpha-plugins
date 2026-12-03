#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 Melody Alpha 插件目录打包成符合市场安全约束的 .zip。

只依赖 Python 3 标准库。输入目录必须直接包含 `plugin.toml` 与入口 `.wasm`
（扁平结构），输出 `<id>-<version>.zip`、64 位小写 sha256，以及可直接贴入
`index.json` 的 JSON 条目。

用法：
    python3 scripts/pack_plugin.py path/to/plugin --author your-name

安全约束（与市场协议一致）：
- 包内只允许扁平结构，不允许子目录、符号链接、绝对路径、`..` 或反斜杠；
- 压缩包 ≤ 32 MiB，解压后 ≤ 64 MiB，文件数 ≤ 64；
- 入口文件必须是包根目录下的 `.wasm` 普通文件。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - 旧版 Python 的兜底
    tomllib = None  # type: ignore[assignment]

try:
    from validate_index import (
        CATEGORIES,
        PERMISSION_KEYS,
        Report,
        check_entry,
    )
except ImportError:  # 支持 `python3 -m scripts.pack_plugin`
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from validate_index import (
        CATEGORIES,
        PERMISSION_KEYS,
        Report,
        check_entry,
    )

MAX_ZIP_BYTES = 32 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_FILES = 64
MAX_MANIFEST_BYTES = 256 * 1024
MAX_ENTRY_BYTES = 64 * 1024 * 1024
DEFAULT_ENTRY_NAME = "plugin.wasm"
ENTRY_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.wasm$")


class PackError(Exception):
    """打包失败（面向用户的错误）。"""


@dataclass
class PackResult:
    zip_path: Path
    zip_size: int
    file_count: int
    uncompressed_size: int
    sha256: str
    entry: dict[str, Any]
    warnings: list[str]


def _strip_toml_comment(value: str) -> str:
    """去掉顶层值末尾的 `#` 注释（忽略字符串内的 #）。"""
    in_string = False
    escaped = False
    for index, char in enumerate(value):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        else:
            if char == '"':
                in_string = True
            elif char == "#":
                return value[:index].rstrip()
    return value.rstrip()


def _parse_minimal_manifest(text: str) -> dict[str, Any]:
    """旧版 Python 的兜底解析：只读取 `[...]` 之前的顶层标量字段。"""
    data: dict[str, Any] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            break
        key, separator, raw_value = stripped.partition("=")
        if not separator:
            continue
        key = key.strip()
        raw_value = _strip_toml_comment(raw_value.strip())
        if (
            len(raw_value) >= 2
            and raw_value.startswith('"')
            and raw_value.endswith('"')
        ):
            try:
                data[key] = json.loads(raw_value)
            except json.JSONDecodeError:
                data[key] = raw_value[1:-1]
        elif raw_value in ("true", "false"):
            data[key] = raw_value == "true"
        else:
            data[key] = raw_value
    return data


def load_manifest(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise PackError("`plugin.toml` 不允许是符号链接")
    if not path.is_file():
        raise PackError(f"找不到插件清单：{path}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PackError(f"读取 `plugin.toml` 失败：{exc}") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise PackError(
            f"`plugin.toml` 过大（{len(raw)} 字节，上限 {MAX_MANIFEST_BYTES} 字节）"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PackError(f"`plugin.toml` 必须是 UTF-8 文本：{exc}") from exc

    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise PackError(f"`plugin.toml` 解析失败：{exc}") from exc
    else:
        data = _parse_minimal_manifest(text)

    if not isinstance(data, dict):
        raise PackError("`plugin.toml` 顶层必须是表（table）")
    return data


def build_permissions(manifest: dict[str, Any]) -> dict[str, Any]:
    raw = manifest.get("permissions", {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PackError("`plugin.toml` 的 `[permissions]` 必须是表（table）")
    unknown = sorted(set(raw) - PERMISSION_KEYS)
    if unknown:
        raise PackError(
            "`plugin.toml` 的 `[permissions]` 含未知字段："
            + "、".join(f"`{key}`" for key in unknown)
        )
    return {
        "fs_read": raw.get("fs_read", False),
        "fs_write": raw.get("fs_write", False),
        "http_domains": raw.get("http_domains", []),
        "kv": raw.get("kv", False),
        "notifications": raw.get("notifications", False),
        "process_exec": raw.get("process_exec", False),
        "bus_invoke": raw.get("bus_invoke", []),
    }


def default_author() -> str:
    """按 GitHub 环境变量 → git config 的顺序推断作者名。"""
    for key in ("GITHUB_ACTOR", "GITHUB_REPOSITORY_OWNER"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    try:
        result = subprocess.run(
            ["git", "config", "--get", "user.name"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip()


def resolve_icon(manifest: dict[str, Any], override: str | None) -> str:
    if override:
        return override
    navigation = manifest.get("navigation")
    if isinstance(navigation, dict):
        icon = navigation.get("icon")
        if isinstance(icon, str) and icon:
            return icon
    return "puzzle"


def check_archive_name(name: str) -> None:
    """显式校验 zip 内路径：拒绝绝对路径、反斜杠、`.` / `..` 与控制字符。"""
    if not name or name.startswith("/") or name.startswith("\\"):
        raise PackError(f"包内路径不允许是绝对路径：`{name}`")
    if "\\" in name:
        raise PackError(f"包内路径不允许包含反斜杠：`{name}`")
    if any(part in ("", ".", "..") for part in name.split("/")):
        raise PackError(f"包内路径不允许包含空段、`.` 或 `..`：`{name}`")
    if "\x00" in name or any(ord(char) < 32 for char in name):
        raise PackError(f"包内路径含非法字符：`{name}`")


def resolve_entry_name(manifest: dict[str, Any]) -> str:
    entry = manifest.get("entry", DEFAULT_ENTRY_NAME)
    if not isinstance(entry, str) or not entry:
        raise PackError("`plugin.toml` 的 `entry` 必须是非空字符串")
    if entry != entry.strip() or "/" in entry or "\\" in entry or entry in (".", ".."):
        raise PackError(
            "市场包只允许扁平结构：`entry` 必须是包根目录下的单个文件名，如 plugin.wasm"
        )
    if not entry.endswith(".wasm"):
        raise PackError("入口 `entry` 必须以 `.wasm` 结尾")
    if ENTRY_NAME_RE.fullmatch(entry) is None:
        raise PackError("入口文件名只能包含字母、数字、`.`、`_`、`-`")
    check_archive_name(entry)
    return entry


def collect_root_files(package_root: Path, warnings: list[str]) -> list[Path]:
    """收集根目录下的普通文件，并强制扁平结构。"""
    files: list[Path] = []
    try:
        entries = sorted(package_root.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        raise PackError(f"读取插件目录失败：{exc}") from exc

    for entry in entries:
        relative = Path(entry.name)
        check_archive_name(relative.as_posix())
        if entry.is_symlink():
            raise PackError(f"不允许符号链接：{relative.as_posix()}")
        if entry.is_dir():
            raise PackError(
                "市场包只允许扁平结构："
                f"发现子目录 `{relative.as_posix()}`。"
                "请把 plugin.toml、入口 .wasm 与需要随包分发的文件放到同一层目录。"
            )
        if not entry.is_file():
            raise PackError(f"只允许普通文件：{relative.as_posix()}")
        if entry.name == ".DS_Store":
            warnings.append(f"已跳过 macOS 垃圾文件：{relative.as_posix()}")
            continue
        files.append(relative)

    files.sort(key=lambda path: path.as_posix())
    return files


def check_package_files(
    package_root: Path,
    files: list[Path],
    manifest_name: str,
    entry_name: str,
) -> int:
    if manifest_name not in {path.name for path in files}:
        raise PackError("插件目录缺少 `plugin.toml`")
    names = {path.name for path in files}
    if entry_name not in names:
        raise PackError(f"插件目录缺少入口文件 `{entry_name}`")

    if len(files) > MAX_FILES:
        raise PackError(f"包内文件数 {len(files)} 超过上限 {MAX_FILES}")

    entry_path = package_root / entry_name
    entry_size = entry_path.stat().st_size
    if entry_size == 0:
        raise PackError(f"入口文件 `{entry_name}` 是空文件")
    if entry_size > MAX_ENTRY_BYTES:
        raise PackError(
            f"入口文件 `{entry_name}` 过大（{entry_size} 字节，上限 {MAX_ENTRY_BYTES}）"
        )

    total = 0
    for relative in files:
        total += (package_root / relative).stat().st_size
    if total > MAX_UNCOMPRESSED_BYTES:
        raise PackError(
            f"解压后总大小 {total} 字节超过上限 {MAX_UNCOMPRESSED_BYTES} 字节"
        )
    return total


def check_wasm_magic(entry_path: Path, warnings: list[str]) -> None:
    try:
        with entry_path.open("rb") as handle:
            magic = handle.read(4)
    except OSError as exc:
        raise PackError(f"读取入口文件失败：{exc}") from exc
    if magic != b"\0asm":
        warnings.append(
            f"入口 `{entry_path.name}` 不是标准 WebAssembly 文件头（\\0asm），"
            "请确认已正确编译到 wasm32-unknown-unknown"
        )


def build_zip(
    package_root: Path,
    files: list[Path],
    output_dir: Path,
    plugin_id: str,
    version: str,
) -> tuple[Path, int]:
    filename = f"{plugin_id}-{version}.zip"
    final_path = output_dir / filename
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{filename}.", suffix=".tmp", dir=str(output_dir)
    )
    os.close(file_descriptor)
    temporary_path = Path(temporary_name)

    try:
        with zipfile.ZipFile(
            temporary_path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as archive:
            for relative in files:
                try:
                    data = (package_root / relative).read_bytes()
                except OSError as exc:
                    raise PackError(f"读取 `{relative.as_posix()}` 失败：{exc}") from exc
                info = zipfile.ZipInfo(
                    relative.as_posix(), date_time=(1980, 1, 1, 0, 0, 0)
                )
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                archive.writestr(info, data, compresslevel=9)

        zip_size = temporary_path.stat().st_size
        if zip_size > MAX_ZIP_BYTES:
            raise PackError(
                f"压缩包 {zip_size} 字节超过上限 {MAX_ZIP_BYTES} 字节"
            )

        with zipfile.ZipFile(temporary_path) as archive:
            infos = archive.infolist()
            if len(infos) != len(files):
                raise PackError("压缩包文件数与输入不一致，已中止")
            if sum(info.file_size for info in infos) > MAX_UNCOMPRESSED_BYTES:
                raise PackError("压缩包解压后总大小超过上限，已中止")
            if any(info.is_dir() for info in infos):
                raise PackError("压缩包不允许目录条目，已中止")

        try:
            os.replace(temporary_path, final_path)
        except OSError as exc:
            raise PackError(f"写入 {final_path} 失败：{exc}") from exc
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    try:
        return final_path, final_path.stat().st_size
    except OSError as exc:
        raise PackError(f"读取输出文件失败：{exc}") from exc


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def make_entry(
    manifest: dict[str, Any],
    args: argparse.Namespace,
    permissions: dict[str, Any],
    author: str,
    sha256: str,
) -> dict[str, Any]:
    description = (
        args.description
        if args.description is not None
        else manifest.get("description", "")
    )
    return {
        "id": manifest.get("id", ""),
        "name": manifest.get("name", ""),
        "version": manifest.get("version", "0.1.0"),
        "author": author,
        "description": description,
        "icon": resolve_icon(manifest, args.icon),
        "category": args.category,
        "tags": list(args.tags),
        "permissions": permissions,
        "homepage": args.homepage,
        "download_url": args.download_url,
        "sha256": sha256,
        "min_host_version": args.min_host_version,
    }


def validate_entry_or_raise(entry: dict[str, Any]) -> Report:
    report = Report()
    check_entry(entry, "插件条目", report)
    if report.errors:
        raise PackError(
            "索引条目未通过校验：\n  - " + "\n  - ".join(report.errors)
        )
    return report


def pack(args: argparse.Namespace) -> PackResult:
    package_root = Path(args.plugin_dir).resolve()
    if not package_root.is_dir():
        raise PackError(f"插件目录不存在或不是目录：{package_root}")

    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = Path.cwd() / output_dir
    output_dir = output_dir.resolve()
    if output_dir == package_root or package_root in output_dir.parents:
        raise PackError("输出目录不能位于插件目录内")

    manifest_path = package_root / "plugin.toml"
    manifest = load_manifest(manifest_path)
    entry_name = resolve_entry_name(manifest)
    permissions = build_permissions(manifest)
    author = args.author if args.author is not None else default_author()
    if not author:
        author = "unknown"

    warnings: list[str] = []
    if author == "unknown":
        warnings.append(
            "未检测到作者名，条目暂用 `unknown`；请用 `--author` 指定，再提交 PR"
        )

    # 先用占位 sha256 做一次完整预检，避免做完压缩才发现元数据不合法。
    preflight_entry = make_entry(manifest, args, permissions, author, "0" * 64)
    validate_entry_or_raise(preflight_entry)

    files = collect_root_files(package_root, warnings)
    uncompressed_size = check_package_files(
        package_root, files, manifest_path.name, entry_name
    )
    check_wasm_magic(package_root / entry_name, warnings)

    if len(files) < 2:
        raise PackError("插件目录至少需要 plugin.toml 与入口 .wasm 两个文件")

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PackError(f"创建输出目录失败：{exc}") from exc

    plugin_id = preflight_entry["id"]
    version = preflight_entry["version"]
    zip_path, zip_size = build_zip(
        package_root, files, output_dir, plugin_id, version
    )
    digest = sha256_file(zip_path)

    final_entry = make_entry(manifest, args, permissions, author, digest)
    report = validate_entry_or_raise(final_entry)
    warnings.extend(report.warnings)

    return PackResult(
        zip_path=zip_path,
        zip_size=zip_size,
        file_count=len(files),
        uncompressed_size=uncompressed_size,
        sha256=digest,
        entry=final_entry,
        warnings=warnings,
    )


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(
        description="把 Melody Alpha 插件目录打包成符合市场规范的 .zip。"
    )
    parser.add_argument(
        "plugin_dir",
        help="包含 plugin.toml 与入口 .wasm 的插件目录（扁平结构）",
    )
    parser.add_argument(
        "-o", "--output-dir", default="dist", help="输出目录（默认 dist）"
    )
    parser.add_argument(
        "--author",
        default=None,
        help="作者名或 GitHub 用户名（默认取 GITHUB_ACTOR / git config user.name）",
    )
    parser.add_argument(
        "--category",
        choices=CATEGORIES,
        default="productivity",
        help="市场分类（默认 productivity）",
    )
    parser.add_argument(
        "--icon",
        default=None,
        help="语义图标名（默认取 plugin.toml 的 navigation.icon，否则 puzzle）",
    )
    parser.add_argument(
        "--description",
        default=None,
        help="覆盖市场简介（默认取 plugin.toml 的 description）",
    )
    parser.add_argument(
        "--tag",
        action="append",
        default=[],
        dest="tags",
        help="检索标签，可重复，如 --tag markdown --tag 笔记",
    )
    parser.add_argument("--homepage", default="", help="项目主页 https://...")
    parser.add_argument(
        "--download-url",
        default="",
        help="GitHub Release 中 .zip 的直链 https://...",
    )
    parser.add_argument(
        "--min-host-version", default="", help="最低宿主版本，如 0.1.0"
    )
    args = parser.parse_args(argv)

    try:
        result = pack(args)
    except PackError as exc:
        print(f"❌ 打包失败：{exc}", file=sys.stderr)
        return 1

    for warning in result.warnings:
        print(f"⚠️  {warning}", file=sys.stderr)

    print("📦 打包完成")
    print(f"   zip      : {result.zip_path}")
    print(f"   字节数   : {result.zip_size}")
    print(f"   文件数   : {result.file_count}")
    print(f"   解压大小 : {result.uncompressed_size} 字节")
    print(f"   sha256   : {result.sha256}")
    print()
    print("可直接贴入 index.json 的条目：")
    print(json.dumps(result.entry, ensure_ascii=False, indent=2))
    print()
    print(
        "提示：把 download_url 换成 GitHub Release 中该 .zip 的直链，"
        "再提交 PR；CI 会再次校验 index.json。"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
