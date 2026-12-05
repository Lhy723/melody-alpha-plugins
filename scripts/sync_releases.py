#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动同步已上架插件的 GitHub Release 新版本。

流程：
1. 从 index.json 条目的 homepage / download_url 解析 GitHub 仓库；
2. 调 GitHub REST API 取 latest Release（忽略 draft / prerelease）；
3. 用语义化版本与当前条目比较，只处理严格更高的版本；
4. 下载 Release 里的 .zip，复用 verify_pr_packages.py 的全套安全闸门；
5. 解析包内 plugin.toml，比较新旧 11 项权限与运行时档位：
   - 权限未扩大且档位未升级 → safe_updates；
   - 任意布尔权限 false→true，或 http_domains / bus_invoke 新增条目，
     或首次声明 / 从 wasm 升级为 sidecar 档位
     → permission_review_updates（必须人工审批）；
6. 输出结构化 JSON、Markdown 巡检报告，并可按模式写回 index.json。

只依赖 Python 3.11+ 标准库，不引入第三方依赖。

用法：
    python3 scripts/sync_releases.py --dry-run \
        --output-json sync-result.json --summary-file sync-summary.md
    python3 scripts/sync_releases.py --apply-safe \
        --output-json sync-result.json --summary-file sync-summary.md
    python3 scripts/sync_releases.py --plugin-id melody.notes --apply-plugin melody.notes
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import verify_pr_packages as verify
except ImportError:  # 支持 `python3 -m scripts.sync_releases`
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import verify_pr_packages as verify

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX = ROOT / "index.json"
VALIDATE_SCRIPT = ROOT / "scripts" / "validate_index.py"

GITHUB_API = "https://api.github.com"
MAX_API_BYTES = 2 * 1024 * 1024
HTTP_TIMEOUT = 30

OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


class SyncError(Exception):
    """单个插件或全局同步失败。"""


class SyncSkip(Exception):
    """正常跳过（没有新版本、非 GitHub 仓库等）。"""


@dataclass(frozen=True)
class GitHubRepo:
    owner: str
    repo: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.full_name}"


@dataclass
class PermissionDiff:
    expanded: bool
    added: dict[str, Any] = field(default_factory=dict)
    removed: dict[str, Any] = field(default_factory=dict)
    old: dict[str, Any] = field(default_factory=dict)
    new: dict[str, Any] = field(default_factory=dict)
    old_runtime_tier: str = "wasm"
    new_runtime_tier: str = "wasm"
    sidecar_entries_added: dict[str, str] = field(default_factory=dict)
    sidecar_entries_removed: dict[str, str] = field(default_factory=dict)

    @property
    def sidecar_escalation(self) -> bool:
        """首次声明或从 wasm 升级为 sidecar：原生可信进程提权。"""
        return (
            self.new_runtime_tier == "sidecar"
            and self.old_runtime_tier != "sidecar"
        )

    @property
    def summary(self) -> str:
        parts: list[str] = []
        if self.sidecar_escalation:
            parts.append(
                f"runtime_tier: {self.old_runtime_tier} → sidecar"
                "（原生可信进程，需人工审批）"
            )
        for key, value in self.added.items():
            if key in verify.PERMISSION_BOOL_KEYS:
                parts.append(f"{key}: false → true")
            else:
                parts.append(
                    f"{key} 新增 {json.dumps(value, ensure_ascii=False)}"
                )
        for key, value in self.removed.items():
            if key in verify.PERMISSION_BOOL_KEYS:
                parts.append(f"{key}: true → false")
            else:
                parts.append(
                    f"{key} 移除 {json.dumps(value, ensure_ascii=False)}"
                )
        if self.sidecar_entries_added:
            parts.append(
                "sidecar_entries 新增 "
                + json.dumps(self.sidecar_entries_added, ensure_ascii=False)
            )
        if self.sidecar_entries_removed:
            parts.append(
                "sidecar_entries 移除 "
                + json.dumps(self.sidecar_entries_removed, ensure_ascii=False)
            )
        return "；".join(parts) if parts else "无变化"

    def to_dict(self) -> dict[str, Any]:
        return {
            "expanded": self.expanded,
            "added": self.added,
            "removed": self.removed,
            "old": self.old,
            "new": self.new,
            "old_runtime_tier": self.old_runtime_tier,
            "new_runtime_tier": self.new_runtime_tier,
            "sidecar_escalation": self.sidecar_escalation,
            "sidecar_entries_added": self.sidecar_entries_added,
            "sidecar_entries_removed": self.sidecar_entries_removed,
        }


@dataclass
class ReleaseUpdate:
    id: str
    repo: GitHubRepo
    old_version: str
    new_version: str
    release_tag: str
    release_url: str
    asset_name: str
    download_url: str
    sha256: str
    package_size: int
    old_permissions: dict[str, Any]
    new_permissions: dict[str, Any]
    permission_diff: PermissionDiff
    entry: dict[str, Any]
    old_runtime_tier: str = "wasm"
    new_runtime_tier: str = "wasm"
    sidecar_entries: dict[str, str] = field(default_factory=dict)
    pr_body: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "repo": self.repo.full_name,
            "repo_url": self.repo.url,
            "old_version": self.old_version,
            "new_version": self.new_version,
            "release_tag": self.release_tag,
            "release_url": self.release_url,
            "asset_name": self.asset_name,
            "download_url": self.download_url,
            "sha256": self.sha256,
            "package_size": self.package_size,
            "old_runtime_tier": self.old_runtime_tier,
            "new_runtime_tier": self.new_runtime_tier,
            "sidecar_entries": self.sidecar_entries,
            "old_permissions": self.old_permissions,
            "new_permissions": self.new_permissions,
            "permission_diff": self.permission_diff.to_dict(),
            "entry": self.entry,
            "pr_body": self.pr_body,
        }


@dataclass
class SyncResult:
    generated_at: str
    checked: int = 0
    global_error: bool = False
    safe_updates: list[ReleaseUpdate] = field(default_factory=list)
    permission_review_updates: list[ReleaseUpdate] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    summary_markdown: str = ""
    safe_pr_body: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "generated_at": self.generated_at,
            "checked": self.checked,
            "global_error": self.global_error,
            "applied": self.applied,
            "safe_updates": [update.to_dict() for update in self.safe_updates],
            "permission_review_updates": [
                update.to_dict() for update in self.permission_review_updates
            ],
            "errors": self.errors,
            "skipped": self.skipped,
            "safe_pr_body": self.safe_pr_body,
        }


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _repo_from_url(url: Any) -> GitHubRepo | None:
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    if host not in ("github.com", "www.github.com"):
        return None
    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) < 2:
        return None
    owner, repo = segments[0], segments[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if OWNER_RE.fullmatch(owner) is None or REPO_RE.fullmatch(repo) is None:
        return None
    if repo in (".", "..") or ".." in repo:
        return None
    return GitHubRepo(owner, repo)


def parse_github_repo(entry: dict[str, Any]) -> GitHubRepo | None:
    """优先 homepage，其次 download_url，解析 GitHub <owner>/<repo>。"""
    for key in ("homepage", "download_url"):
        repo = _repo_from_url(entry.get(key))
        if repo is not None:
            return repo
    return None


def _api_request(url: str, token: str | None) -> urllib.request.Request:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "melody-alpha-plugin-sync/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


def fetch_latest_release(repo: GitHubRepo, token: str | None) -> dict[str, Any]:
    """GET /repos/<owner>/<repo>/releases/latest，忽略 draft / prerelease。"""
    token = token or os.environ.get("GITHUB_TOKEN")
    url = f"{GITHUB_API}/repos/{repo.owner}/{repo.repo}/releases/latest"
    request = _api_request(url, token)

    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            raw = response.read(MAX_API_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise SyncSkip("仓库没有公开的 latest Release") from exc
        if exc.code in (403, 429):
            raise SyncError(
                f"GitHub API 限流或拒绝：HTTP {exc.code}（可配置 GITHUB_TOKEN 提高限额）"
            ) from exc
        raise SyncError(
            f"GitHub API 请求失败：HTTP {exc.code} {exc.reason}"
        ) from exc
    except (
        urllib.error.URLError,
        TimeoutError,
        http.client.HTTPException,
        OSError,
    ) as exc:
        raise SyncError(f"GitHub API 请求失败：{exc}") from exc

    if len(raw) > MAX_API_BYTES:
        raise SyncError("GitHub API 响应超过 2 MiB 上限")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SyncError(f"GitHub API 返回了非法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise SyncError("GitHub API 返回的 Release 不是对象")
    if data.get("draft") or data.get("prerelease"):
        raise SyncSkip("latest Release 是 draft 或 prerelease，已忽略")
    if not isinstance(data.get("tag_name"), str):
        raise SyncError("Release 缺少 tag_name")
    return data


def parse_tag_version(tag: Any) -> str:
    if not isinstance(tag, str) or not tag:
        raise SyncError("Release 缺少合法的 tag_name")
    version = tag[1:] if tag[:1] in ("v", "V") else tag
    try:
        verify.parse_semver(version)
    except verify.VerificationError as exc:
        raise SyncError(f"Release tag `{tag}` 不是语义化版本") from exc
    return version


def match_zip_asset(
    release: dict[str, Any], plugin_id: str, version: str
) -> dict[str, Any]:
    """优先精确匹配 <id>-<version>.zip，否则接受唯一的 .zip 资产。"""
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise SyncError("Release 缺少 assets 数组")

    zip_assets: list[dict[str, Any]] = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        url = asset.get("browser_download_url")
        if not isinstance(name, str) or not isinstance(url, str) or not url:
            continue
        if asset.get("state") not in (None, "uploaded"):
            continue
        if not name.lower().endswith(".zip"):
            continue
        size = asset.get("size")
        zip_assets.append(
            {
                "name": name,
                "download_url": url,
                "size": size if isinstance(size, int) else None,
            }
        )

    if not zip_assets:
        raise SyncError("Release 中没有 .zip 安装包")

    exact_name = f"{plugin_id}-{version}.zip"
    exact = [asset for asset in zip_assets if asset["name"] == exact_name]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise SyncError(f"Release 中存在多个同名资产 `{exact_name}`")
    if len(zip_assets) == 1:
        return zip_assets[0]

    names = "、".join(f"`{asset['name']}`" for asset in zip_assets)
    raise SyncError(
        f"Release 中存在多个 .zip 资产，无法唯一定位：{names}"
    )


def compare_permissions(
    old_perms: Any,
    new_perms: Any,
    *,
    old_runtime_tier: str = "wasm",
    new_runtime_tier: str = "wasm",
    old_sidecar_entries: dict[str, str] | None = None,
    new_sidecar_entries: dict[str, str] | None = None,
) -> PermissionDiff:
    """归一化比较 11 项权限与运行时档位。

    任何权限新增、sidecar_entries 新增，或首次声明 / 从 wasm 升级为
    sidecar 档位，都会置 ``expanded=True``，强制走提权审批。
    """
    old = verify.normalize_permissions(old_perms, "index.json")
    new = verify.normalize_permissions(new_perms, "plugin.toml")
    old_tier = verify.normalize_runtime_tier(old_runtime_tier, "index.json")
    new_tier = verify.normalize_runtime_tier(new_runtime_tier, "plugin.toml")
    old_sidecars = verify.normalize_sidecar_entries(
        old_sidecar_entries or {}, "index.json"
    )
    new_sidecars = verify.normalize_sidecar_entries(
        new_sidecar_entries or {}, "plugin.toml"
    )

    added: dict[str, Any] = {}
    removed: dict[str, Any] = {}

    for key in verify.PERMISSION_BOOL_KEYS:
        if not old[key] and new[key]:
            added[key] = True
        elif old[key] and not new[key]:
            removed[key] = True

    for key in verify.PERMISSION_LIST_KEYS:
        old_items = list(old[key])
        new_items = list(new[key])
        old_set = set(old_items)
        new_set = set(new_items)
        added_items: list[str] = []
        removed_items: list[str] = []
        for item in new_items:
            if item not in old_set and item not in added_items:
                added_items.append(item)
        for item in old_items:
            if item not in new_set and item not in removed_items:
                removed_items.append(item)
        if added_items:
            added[key] = added_items
        if removed_items:
            removed[key] = removed_items

    sidecar_entries_added = {
        key: path
        for key, path in new_sidecars.items()
        if old_sidecars.get(key) != path
    }
    sidecar_entries_removed = {
        key: path
        for key, path in old_sidecars.items()
        if new_sidecars.get(key) != path
    }

    escalates = new_tier == "sidecar" and old_tier != "sidecar"
    return PermissionDiff(
        expanded=bool(added) or bool(sidecar_entries_added) or escalates,
        added=added,
        removed=removed,
        old=old,
        new=new,
        old_runtime_tier=old_tier,
        new_runtime_tier=new_tier,
        sidecar_entries_added=sidecar_entries_added,
        sidecar_entries_removed=sidecar_entries_removed,
    )


def _json_value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _cell(value: Any) -> str:
    return verify.md_cell(value)


def _permission_change_text(key: str, diff: PermissionDiff) -> str:
    old_value = diff.old[key]
    new_value = diff.new[key]
    if old_value == new_value:
        return "—"
    if key in verify.PERMISSION_BOOL_KEYS:
        return f"{str(old_value).lower()} → {str(new_value).lower()}"
    parts: list[str] = []
    if key in diff.added:
        parts.append(f"新增 {_json_value(diff.added[key])}")
    if key in diff.removed:
        parts.append(f"移除 {_json_value(diff.removed[key])}")
    return "；".join(parts) if parts else "—"


def _permission_table(diff: PermissionDiff) -> list[str]:
    lines = [
        "| 权限 | 旧值 | 新值 | 变化 |",
        "| --- | --- | --- | --- |",
    ]
    for key in verify.PERMISSION_ORDER:
        old_text = _json_value(diff.old[key])
        new_text = _json_value(diff.new[key])
        change_text = _permission_change_text(key, diff)
        if key in verify.HIGH_RISK_KEYS and key in diff.added:
            key_text = f"**{key}** ⚠️"
            new_text = f"**{new_text}**"
            change_text = f"**{change_text}**"
        else:
            key_text = key
        lines.append(
            f"| {_cell(key_text)} | {_cell(old_text)} | "
            f"{_cell(new_text)} | {_cell(change_text)} |"
        )
    return lines


def _high_risk_additions(diff: PermissionDiff) -> list[str]:
    findings: list[str] = []
    if diff.sidecar_escalation:
        findings.append(
            f"runtime_tier: {diff.old_runtime_tier} → sidecar"
            "（原生可信进程，不受 WASM 权限沙箱限制）"
        )
    if diff.added.get("fs_write"):
        findings.append("fs_write: false → true")
    if diff.added.get("process_exec"):
        findings.append("process_exec: false → true")
    for key in ("pty", "background_daemon", "local_server", "os_automation"):
        if diff.added.get(key):
            findings.append(f"{key}: false → true")
    if diff.added.get("http_domains"):
        findings.append(
            "http_domains 新增 "
            + _json_value(diff.added["http_domains"])
        )
    if diff.sidecar_entries_added:
        findings.append(
            "sidecar_entries 新增 "
            + _json_value(diff.sidecar_entries_added)
        )
    return findings


SIDECAR_ESCALATION_WARNING = (
    "原生可信进程（Sidecar），不受 WASM 权限沙箱限制，需人工审批"
)


def render_permission_pr_body(update: ReleaseUpdate) -> str:
    diff = update.permission_diff
    lines = [
        f"## 插件更新待审批：`{update.id}`",
        "",
    ]
    if diff.sidecar_escalation:
        lines.extend(
            [
                f"> ⚠️ **{SIDECAR_ESCALATION_WARNING}。**",
                "> 本插件的原生进程以当前用户身份运行，能力不受 WASM 沙箱约束；"
                "请逐项核对二进制来源与权限声明后再合并。",
                "",
            ]
        )
    lines.extend(
        [
            f"- 仓库：[{update.repo.full_name}]({update.repo.url})",
            f"- 版本：`{update.old_version}` → `{update.new_version}`",
            f"- Release：[{update.release_tag}]({update.release_url})",
            f"- 安装包：`{update.asset_name}`"
            f"（{verify.format_bytes(update.package_size)}）",
            f"- SHA-256：`{update.sha256}`",
            "",
            "### 运行时档位",
            "",
            f"- 旧档位：`{diff.old_runtime_tier}`",
            f"- 新档位：`{diff.new_runtime_tier}`",
        ]
    )
    if diff.sidecar_escalation:
        lines.append(f"- ⚠️ **{SIDECAR_ESCALATION_WARNING}**")
    if update.sidecar_entries:
        lines.append(
            "- 原生二进制："
            + "、".join(
                f"`{key}` → `{path}`"
                for key, path in update.sidecar_entries.items()
            )
        )
    lines.extend(["", "### 权限变更", ""])
    lines.extend(_permission_table(diff))
    lines.append("")
    lines.append("### 高危权限新增")
    lines.append("")
    high_risk = _high_risk_additions(diff)
    if high_risk:
        for item in high_risk:
            lines.append(f"- ⚠️ {item}")
    else:
        lines.append("本次权限扩大未涉及高危权限。")
    lines.extend(
        [
            "",
            "> 本 PR 由自动同步机器人创建。权限扩大或 Sidecar 档位升级必须由仓库 Owner 人工审核后合并，禁止自动合并。",
            "",
        ]
    )
    return "\n".join(lines)


def render_safe_pr_body(updates: list[ReleaseUpdate]) -> str:
    lines = [
        "## 自动同步：权限未变化，已通过安全体检",
        "",
    ]
    if not updates:
        lines.append("本次巡检没有安全更新。")
    else:
        lines.append("| 插件 | 版本 | 包体积 | SHA-256 | 仓库 |")
        lines.append("| --- | --- | ---: | --- | --- |")
        for update in updates:
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{_cell(update.id)}`",
                        _cell(f"{update.old_version} → {update.new_version}"),
                        _cell(verify.format_bytes(update.package_size)),
                        _cell(f"{update.sha256[:16]}…"),
                        _cell(update.repo.full_name),
                    ]
                )
                + " |"
            )
        lines.extend(
            [
                "",
                "> 本 PR 由自动同步机器人创建；包已通过 SHA-256、ZIP 安全闸门、"
                "`plugin.toml` 清单与入口检查，且权限未扩大、运行时档位未升级。",
            ]
        )
    lines.append("")
    return "\n".join(lines)


def build_update(
    old_entry: dict[str, Any],
    repo: GitHubRepo,
    release: dict[str, Any],
    version: str,
    asset: dict[str, Any],
    allow_local_url: bool,
) -> ReleaseUpdate:
    plugin_id = old_entry["id"]
    package_path: Path | None = None
    try:
        package_path, package_size = verify.download_package(
            asset["download_url"], allow_local_url
        )
        digest = verify.sha256_file(package_path)
        facts = verify.inspect_package(
            package_path,
            {"id": plugin_id, "version": version},
            check_permissions=False,
            check_runtime_tier=False,
        )

        old_permissions = verify.normalize_permissions(
            old_entry.get("permissions", {}), "index.json"
        )
        old_runtime_tier = verify.normalize_runtime_tier(
            old_entry.get("runtime_tier", "wasm"), "index.json"
        )
        old_sidecar_entries = verify.normalize_sidecar_entries(
            old_entry.get("sidecar_entries", {}), "index.json"
        )
        diff = compare_permissions(
            old_permissions,
            facts.manifest_permissions,
            old_runtime_tier=old_runtime_tier,
            new_runtime_tier=facts.runtime_tier,
            old_sidecar_entries=old_sidecar_entries,
            new_sidecar_entries=facts.sidecar_entries,
        )

        new_entry = dict(old_entry)
        new_entry.update(
            {
                "version": version,
                "download_url": asset["download_url"],
                "sha256": digest,
                "permissions": facts.manifest_permissions,
                "runtime_tier": facts.runtime_tier,
            }
        )
        if facts.sidecar_entries:
            new_entry["sidecar_entries"] = facts.sidecar_entries
        else:
            new_entry.pop("sidecar_entries", None)

        release_tag = str(release.get("tag_name", ""))
        release_url = release.get("html_url")
        if not isinstance(release_url, str) or not release_url:
            release_url = f"{repo.url}/releases/tag/{release_tag}"

        update = ReleaseUpdate(
            id=plugin_id,
            repo=repo,
            old_version=str(old_entry.get("version", "")),
            new_version=version,
            release_tag=release_tag,
            release_url=release_url,
            asset_name=asset["name"],
            download_url=asset["download_url"],
            sha256=digest,
            package_size=package_size,
            old_permissions=old_permissions,
            new_permissions=facts.manifest_permissions,
            permission_diff=diff,
            entry=new_entry,
            old_runtime_tier=old_runtime_tier,
            new_runtime_tier=facts.runtime_tier,
            sidecar_entries=dict(facts.sidecar_entries),
        )
        if diff.expanded:
            update.pr_body = render_permission_pr_body(update)
        return update
    finally:
        if package_path is not None:
            try:
                package_path.unlink(missing_ok=True)
            except OSError:
                pass


def sync_entry(
    entry: dict[str, Any],
    *,
    token: str | None,
    allow_local_url: bool,
    release_fetcher: Callable[[GitHubRepo, str | None], dict[str, Any]],
) -> ReleaseUpdate:
    plugin_id = entry["id"]
    repo = parse_github_repo(entry)
    if repo is None:
        raise SyncSkip("homepage / download_url 不是 GitHub 仓库")

    release = release_fetcher(repo, token)
    if release.get("draft") or release.get("prerelease"):
        raise SyncSkip("latest Release 是 draft 或 prerelease，已忽略")

    version = parse_tag_version(release.get("tag_name"))
    old_version = entry.get("version")
    if not isinstance(old_version, str):
        raise SyncError("索引条目的 version 不是字符串")
    try:
        greater = verify.compare_semver(version, old_version) > 0
    except verify.VerificationError as exc:
        raise SyncError(f"版本比较失败：{exc}") from exc
    if not greater:
        raise SyncSkip(f"当前 `{old_version}` 已是同版或更高")

    asset = match_zip_asset(release, plugin_id, version)
    return build_update(entry, repo, release, version, asset, allow_local_url)


def run_sync(
    index_path: Path,
    *,
    plugin_id: str | None = None,
    token: str | None = None,
    allow_local_url: bool = False,
    release_fetcher: Callable[
        [GitHubRepo, str | None], dict[str, Any]
    ] = fetch_latest_release,
) -> SyncResult:
    text = index_path.read_text(encoding="utf-8")
    plugins = verify.parse_index_text(text, str(index_path))

    result = SyncResult(generated_at=now_utc())
    if plugin_id is not None and not any(
        entry.get("id") == plugin_id for entry in plugins
    ):
        result.errors.append(
            {
                "id": plugin_id,
                "repo": "",
                "stage": "discover",
                "message": "索引中不存在该插件 id",
            }
        )
        result.global_error = True
        return result

    for entry in plugins:
        if plugin_id is not None and entry.get("id") != plugin_id:
            continue
        result.checked += 1
        entry_id = str(entry.get("id", ""))
        repo: GitHubRepo | None = None
        stage = "discover"
        try:
            stage = "parse-repo"
            repo = parse_github_repo(entry)
            if repo is None:
                raise SyncSkip("homepage / download_url 不是 GitHub 仓库")
            stage = "fetch-release"
            update = sync_entry(
                entry,
                token=token,
                allow_local_url=allow_local_url,
                release_fetcher=release_fetcher,
            )
            if update.permission_diff.expanded:
                result.permission_review_updates.append(update)
            else:
                result.safe_updates.append(update)
        except SyncSkip as exc:
            result.skipped.append(
                {
                    "id": entry_id,
                    "repo": repo.full_name if repo else "",
                    "reason": str(exc),
                }
            )
        except (SyncError, verify.VerificationError) as exc:
            result.errors.append(
                {
                    "id": entry_id,
                    "repo": repo.full_name if repo else "",
                    "stage": stage,
                    "message": str(exc),
                }
            )
        except Exception as exc:  # 单插件故障隔离
            result.errors.append(
                {
                    "id": entry_id,
                    "repo": repo.full_name if repo else "",
                    "stage": stage,
                    "message": f"未预期错误：{exc}",
                }
            )

    result.safe_pr_body = render_safe_pr_body(result.safe_updates)
    return result


def _write_index_validated(index_path: Path, data: dict[str, Any]) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=".index-sync-", suffix=".json", dir=str(index_path.parent)
    )
    os.close(file_descriptor)
    temporary_path = Path(temporary_name)
    try:
        try:
            temporary_path.write_text(payload, encoding="utf-8")
        except OSError as exc:
            raise SyncError(f"写入临时索引失败：{exc}") from exc
        try:
            proc = subprocess.run(
                [sys.executable, str(VALIDATE_SCRIPT), str(temporary_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise SyncError(f"调用 validate_index.py 失败：{exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise SyncError(f"写回后校验失败：{detail}")
        try:
            os.replace(temporary_path, index_path)
        except OSError as exc:
            raise SyncError(f"替换 index.json 失败：{exc}") from exc
    finally:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass


def apply_updates(index_path: Path, updates: list[ReleaseUpdate]) -> list[str]:
    """把指定更新写回 index.json，写回前用 validate_index.py 校验临时文件。"""
    if not updates:
        return []

    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"读取 index.json 失败：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
        raise SyncError("index.json 结构非法，无法写回")

    updates_by_id = {update.id: update for update in updates}
    applied: list[str] = []
    for index, entry in enumerate(data["plugins"]):
        if not isinstance(entry, dict):
            continue
        entry_id = entry.get("id")
        if entry_id in updates_by_id:
            data["plugins"][index] = updates_by_id[entry_id].entry
            applied.append(entry_id)

    if not applied:
        return []
    data["updated_at"] = now_utc()
    _write_index_validated(index_path, data)
    return applied


def render_summary(result: SyncResult) -> str:
    lines = [
        "# 插件 Release 自动同步报告",
        "",
        f"- 时间：{result.generated_at}",
        f"- 检查插件：{result.checked} 个",
        (
            f"- 结果：安全更新 {len(result.safe_updates)} 个、"
            f"待审批 {len(result.permission_review_updates)} 个、"
            f"跳过 {len(result.skipped)} 个、错误 {len(result.errors)} 个；"
            f"本次写回索引 {len(result.applied)} 个"
        ),
        "",
    ]

    if result.safe_updates:
        lines.extend(
            [
                "## 安全更新（权限未变化）",
                "",
                "| 插件 | 版本 | 包体积 | SHA-256 | 状态 |",
                "| --- | --- | ---: | --- | --- |",
            ]
        )
        for update in result.safe_updates:
            status = "✅ 已写回" if update.id in result.applied else "待写回"
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{_cell(update.id)}`",
                        _cell(f"{update.old_version} → {update.new_version}"),
                        _cell(verify.format_bytes(update.package_size)),
                        _cell(f"{update.sha256[:16]}…"),
                        status,
                    ]
                )
                + " |"
            )
        lines.append("")

    if result.permission_review_updates:
        lines.extend(
            [
                "## 待审批（权限扩大 / Sidecar 提权）",
                "",
                "| 插件 | 版本 | 变更 | 状态 |",
                "| --- | --- | --- | --- |",
            ]
        )
        for update in result.permission_review_updates:
            status = "⚠️ 待 Owner 审批"
            if update.permission_diff.sidecar_escalation:
                status = "⚠️ Sidecar 提权，待 Owner 审批"
            if update.id in result.applied:
                status = "⚠️ 已写回索引，待审批"
            lines.append(
                "| "
                + " | ".join(
                    [
                        f"`{_cell(update.id)}`",
                        _cell(f"{update.old_version} → {update.new_version}"),
                        _cell(update.permission_diff.summary),
                        status,
                    ]
                )
                + " |"
            )
        lines.append("")

    if result.skipped:
        lines.extend(["## 跳过", ""])
        for item in result.skipped:
            lines.append(
                f"- `{_cell(item['id'])}`：{verify.md_text(item['reason'])}"
            )
        lines.append("")

    if result.errors:
        lines.extend(["## 错误", ""])
        for item in result.errors:
            repo = f"（{item['repo']}）" if item.get("repo") else ""
            stage = f"[{item.get('stage', 'unknown')}] "
            lines.append(
                f"- ❌ `{_cell(item['id'])}`{repo}：{stage}"
                f"{verify.md_text(item['message'])}"
            )
        lines.append("")

    if (
        not result.safe_updates
        and not result.permission_review_updates
        and not result.errors
        and not result.skipped
    ):
        lines.append("本次巡检没有发现新版本。")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_outputs(
    result: SyncResult,
    json_path: Path | None,
    summary_path: Path | None,
) -> None:
    if json_path is not None:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if summary_path is not None:
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(result.summary_markdown, encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="自动同步已上架插件的 GitHub Release 新版本。"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="只巡检与输出报告，不写回 index.json",
    )
    mode.add_argument(
        "--apply-safe",
        action="store_true",
        help="把权限未扩大的 safe_updates 写回 index.json",
    )
    mode.add_argument(
        "--apply-plugin",
        metavar="ID",
        help="只写回指定插件的新条目（用于提权审批分支）",
    )
    parser.add_argument(
        "--plugin-id",
        help="只巡检指定插件 id（可与 --apply-safe 搭配）",
    )
    parser.add_argument(
        "--output-json",
        metavar="PATH",
        help="把结构化结果写入 JSON 文件",
    )
    parser.add_argument(
        "--summary-file",
        metavar="PATH",
        help="把 Markdown 巡检报告写入文件",
    )
    parser.add_argument(
        "--index",
        default=str(DEFAULT_INDEX),
        help="索引文件路径（默认仓库根目录 index.json）",
    )
    parser.add_argument(
        "--allow-local-url",
        action="store_true",
        help="本地测试用：放行 file:// 与 http://127.0.0.1 的资产地址",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.apply_plugin and args.plugin_id and args.apply_plugin != args.plugin_id:
        parser.error("--apply-plugin 与 --plugin-id 必须一致")

    index_path = Path(args.index)
    target = args.plugin_id or args.apply_plugin
    token = os.environ.get("GITHUB_TOKEN")

    try:
        result = run_sync(
            index_path,
            plugin_id=target,
            token=token,
            allow_local_url=args.allow_local_url,
        )
    except (
        OSError,
        UnicodeDecodeError,
        SyncError,
        verify.VerificationError,
    ) as exc:
        result = SyncResult(generated_at=now_utc(), global_error=True)
        result.errors.append(
            {
                "id": target or "",
                "repo": "",
                "stage": "load-index",
                "message": str(exc),
            }
        )

    try:
        if args.apply_safe:
            result.applied = apply_updates(index_path, result.safe_updates)
        elif args.apply_plugin:
            matches = [
                update
                for update in result.safe_updates
                + result.permission_review_updates
                if update.id == args.apply_plugin
            ]
            result.applied = apply_updates(index_path, matches)
    except SyncError as exc:
        result.errors.append(
            {
                "id": target or "",
                "repo": "",
                "stage": "apply",
                "message": str(exc),
            }
        )
        result.global_error = True

    result.summary_markdown = render_summary(result)

    json_path = Path(args.output_json) if args.output_json else None
    summary_path = Path(args.summary_file) if args.summary_file else None
    try:
        write_outputs(result, json_path, summary_path)
    except OSError as exc:
        print(f"❌ 写入输出文件失败：{exc}", file=sys.stderr)
        return 1

    if summary_path is not None:
        print(f"巡检报告：{summary_path}")
    else:
        print(result.summary_markdown, end="")
    if json_path is not None:
        print(f"结构化结果：{json_path}")

    if result.global_error:
        print("❌ 同步存在全局错误，详见报告。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
